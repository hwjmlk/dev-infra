"""仓库内 compose 测试 fixture 的字段契约检查（生成器新鲜度由 mise fixture-check 直接校验）。"""

import json
import unittest
from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "compose_services.json"
EXPECTED_FIELDS = {
    "depends_on",
    "image",
    "mem_limit",
    "ports",
    "profiles",
    "tmpfs",
    "volumes",
}


class CommittedFixtureTest(unittest.TestCase):
    def test_fixture_has_only_expected_services_fields_and_no_secrets(self) -> None:
        text = FIXTURE.read_text(encoding="utf-8")
        fx = json.loads(text)
        self.assertEqual(set(fx), {"caddy", "kafka", "mongo-express", "mysql", "nginx"})
        # fixture 不导出 environment，结构上杜绝密钥；bind 路径用 <ROOT> 占位，不含本机临时路径
        self.assertNotIn("/var/folders/", text)
        self.assertNotIn("/private/var/", text)
        for svc in fx.values():
            self.assertEqual(set(svc), EXPECTED_FIELDS)
            self.assertIn("published", svc["ports"][0])
            self.assertIn("target", svc["ports"][0])
            for m in svc["volumes"]:
                if m["type"] == "bind":
                    self.assertTrue(m["source"].startswith("<ROOT>/"), m["source"])


if __name__ == "__main__":
    unittest.main()
