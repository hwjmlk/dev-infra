"""fixture 生成器的纯函数投影规则与仓库内 fixture 卫生检查（不调用 Docker）。"""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "compose_services.json"


def load_generator():
    spec = importlib.util.spec_from_file_location(
        "update_compose_fixture", ROOT / "scripts" / "update_compose_fixture.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FixtureProjectionTest(unittest.TestCase):
    def test_project_service_normalizes_bind_paths_ports_and_keys(self) -> None:
        mod = load_generator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            src = root / "config" / "nginx"
            src.mkdir(parents=True)
            cfg = {
                "image": "nginx:1.30.4",
                "mem_limit": 134217728,
                "ports": [
                    {
                        "published": "8081",
                        "target": 80,
                        "protocol": "tcp",
                        "host_ip": "127.0.0.1",
                        "mode": "ingress",
                    }
                ],
                "depends_on": {
                    "z-service": {"condition": "service_started", "restart": True},
                    "a": {},
                },
                "tmpfs": ["/tmp/b", "/tmp/a"],
                "volumes": [
                    {
                        "type": "bind",
                        "source": str(src),
                        "target": "/usr/share/nginx/html",
                        "bind": {"create_host_path": True},
                    },
                    {"type": "volume", "source": "html-data", "target": "/data"},
                ],
                "environment": {"B": None, "A": 123},
            }
            projected = mod._project_service(cfg, root)
            self.assertEqual(projected["volumes"][0]["source"], "<ROOT>/config/nginx")
            self.assertNotIn("bind", projected["volumes"][0])
            self.assertEqual(
                projected["ports"],
                [{"host_ip": "127.0.0.1", "protocol": "tcp", "published": "8081", "target": 80}],
            )
            self.assertEqual(list(projected["depends_on"]), ["a", "z-service"])
            self.assertEqual(projected["depends_on"]["z-service"], {"condition": "service_started"})
            self.assertEqual(projected["tmpfs"], ["/tmp/a", "/tmp/b"])
            self.assertEqual(projected["mem_limit"], "134217728")
            self.assertEqual(projected["environment"], {"A": "123", "B": ""})

    def test_committed_fixture_is_clean_subset_projection(self) -> None:
        fx = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(set(fx), {"caddy", "kafka", "mongo-express", "mysql", "nginx"})
        text = FIXTURE.read_text(encoding="utf-8")
        self.assertNotIn("/var/folders/", text)
        self.assertNotIn("/private/var/", text)
        self.assertNotIn("FixtureDummy", FIXTURE.name)
        for svc in fx.values():
            self.assertEqual(
                set(svc),
                {
                    "depends_on",
                    "environment",
                    "image",
                    "mem_limit",
                    "ports",
                    "profiles",
                    "tmpfs",
                    "volumes",
                },
            )
            for m in svc["volumes"]:
                if m["type"] == "bind":
                    self.assertTrue(m["source"].startswith("<ROOT>/"), m["source"])
        for name in ("mysql", "mongo-express"):
            for env_key, val in fx[name]["environment"].items():
                if any(tag in env_key for tag in ("PASSWORD", "SECRET", "TOKEN")) and val:
                    self.assertTrue(
                        val.startswith("FixtureDummy_"), f"{name}.{env_key} 应使用固定假密钥"
                    )


if __name__ == "__main__":
    unittest.main()
