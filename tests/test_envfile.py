"""envfile 测试：临时目录真实读写 .env，密钥强度与转义规则。"""

from __future__ import annotations

import base64
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devinfra import envfile
from devinfra.docker import DevError, UsageError
from devinfra.envfile import SecretSpec, load_spec, weak_secret_reason


class SecretRuleTest(unittest.TestCase):
    def test_urlsafe_and_base64_generation_pass_own_rules(self) -> None:
        spec = load_spec()
        self.assertGreaterEqual(len(spec.secrets), 10)
        for s in spec.secrets.values():
            for _ in range(5):
                val = envfile.generate_secret(s)
                self.assertIsNone(weak_secret_reason(val, s), f"{s.name} 生成值未通过自身规则")

    def test_placeholder_and_weak_words_rejected(self) -> None:
        s = SecretSpec(name="X_PASSWORD", min_length=12)
        self.assertIsNotNone(weak_secret_reason("change-me-x-password", s))
        self.assertIsNotNone(weak_secret_reason("MySuperSecret123", s))
        self.assertIsNotNone(weak_secret_reason("short123", s))
        self.assertIsNone(weak_secret_reason("k9F2mQ7vL4xR8pT1", s))

    def test_base64_token_requires_min_decoded_bytes(self) -> None:
        s = SecretSpec(name="TOKEN", generator="base64", base64_min_bytes=32)
        ok = base64.b64encode(b"a" * 40).decode()
        too_short = base64.b64encode(b"a" * 16).decode()
        self.assertIsNone(weak_secret_reason(ok, s))
        self.assertIn("不足", weak_secret_reason(too_short, s) or "")
        self.assertIsNotNone(weak_secret_reason("not-valid-base64!!!", s))

    def test_url_safe_enforced(self) -> None:
        s = SecretSpec(name="MONGO", url_safe=True)
        self.assertIsNotNone(weak_secret_reason("abc123+/=def456ghi", s))
        self.assertIsNone(weak_secret_reason("abc123._~-def456ghi", s))

    def test_init_does_not_rotate_password_with_changeme_substring(self) -> None:
        s = SecretSpec(name="X_PASSWORD", min_length=16)
        # 不是占位符前缀/精确值，init_env 不应在 --force 时擅自轮换用户密码
        custom = "MyCustomChangemeLikePhrase9zK2mQ7v"
        self.assertFalse(envfile.is_placeholder_secret(custom, s))
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text(f"MYSQL_ROOT_PASSWORD={custom}\n", encoding="utf-8")
            with patch.object(envfile, "DOTENV_PATH", env_path):
                _, kept, rotated = envfile.init_env(load_spec(), force=True)
            self.assertIn("MYSQL_ROOT_PASSWORD", kept)
            self.assertNotIn("MYSQL_ROOT_PASSWORD", rotated)
            self.assertIn(custom, env_path.read_text(encoding="utf-8"))


class EnvFileTest(unittest.TestCase):
    def test_parse_dotenv_handles_quotes_and_inline_comments(self) -> None:
        text = (
            "# comment\n"
            'export BIND_ADDR="0.0.0.0" # 局域网绑定\n'
            "INFRA_HOST='example.internal'\n"
            "PLAIN=12345 # port\n"
            "DUP=first\n"
            "DUP=second\n"
        )
        vals = envfile.parse_dotenv(text)
        self.assertEqual(
            vals,
            {
                "BIND_ADDR": "0.0.0.0",
                "INFRA_HOST": "example.internal",
                "PLAIN": "12345",
                "DUP": "second",
            },
        )

    def test_format_env_value_escapes_dollar_and_quotes(self) -> None:
        formatted = envfile.format_env_value('a$b"c\\d')
        self.assertEqual(formatted, '"a\\$b\\"c\\\\d"')
        # 解析结果需与写入值一致，且吞掉行内注释（对齐 Compose 双引号转义语义）
        self.assertEqual(envfile.parse_dotenv_line(f"V={formatted} # 注释"), ("V", 'a$b"c\\d'))
        self.assertEqual(envfile.parse_dotenv_line(r"V='a\$b'"), ("V", r"a\$b"))

    def test_init_preserves_comments_and_existing_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text(
                '# 我的注释\nMYSQL_PORT=13306\nMYSQL_ROOT_PASSWORD="keep-me-existing-secret"\n'
            )
            with patch.object(envfile, "DOTENV_PATH", env_path):
                generated, kept, rotated = envfile.init_env(load_spec(), force=True)
                text = env_path.read_text()
                mode = stat.S_IMODE(env_path.stat().st_mode)

            self.assertEqual(mode, 0o600)
            self.assertIn("MYSQL_ROOT_PASSWORD", kept)
            self.assertIn("# 我的注释\nMYSQL_PORT=13306", text)
            self.assertIn('MYSQL_ROOT_PASSWORD="keep-me-existing-secret"', text)
            self.assertIn("REDIS_PASSWORD", generated)
            self.assertEqual(rotated, [])

            # 不带 --force 拒绝覆盖
            with patch.object(envfile, "DOTENV_PATH", env_path):
                with self.assertRaises(DevError):
                    envfile.init_env(load_spec(), force=False)
                # --rotate 不带 --force 报 UsageError（退出码 2）
                with self.assertRaises(UsageError):
                    envfile.init_env(load_spec(), force=False, rotate=True)

    def test_force_replaces_placeholder_but_keeps_real_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text(
                "MYSQL_ROOT_PASSWORD=change-me-mysql-root-password\n"
                "REDIS_PASSWORD=k9F2mQ7vL4xR8pT1\n"
            )
            with patch.object(envfile, "DOTENV_PATH", env_path):
                generated, kept, rotated = envfile.init_env(load_spec(), force=True)
            text = env_path.read_text()
            self.assertIn("MYSQL_ROOT_PASSWORD", rotated)
            self.assertIn("REDIS_PASSWORD", kept)
            self.assertIn("REDIS_PASSWORD=k9F2mQ7vL4xR8pT1", text)
            self.assertNotIn("change-me-mysql-root-password", text)
            self.assertIn("POSTGRES_PASSWORD", generated)

    def test_force_dedups_kept_secret_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text(
                "MYSQL_ROOT_PASSWORD=keep-me-existing-secret\n"
                "MYSQL_ROOT_PASSWORD=keep-me-existing-secret\n",
                encoding="utf-8",
            )
            with patch.object(envfile, "DOTENV_PATH", env_path):
                envfile.init_env(load_spec(), force=True)
            lines = [
                ln
                for ln in env_path.read_text(encoding="utf-8").splitlines()
                if ln.startswith("MYSQL_ROOT_PASSWORD=")
            ]
            self.assertEqual(lines, ["MYSQL_ROOT_PASSWORD=keep-me-existing-secret"])

    def test_default_ref_regex_ignores_escaped_double_dollar(self) -> None:
        found = envfile._DEFAULT_REF_RE.findall("A=$${ESCAPED:-no} B=${REAL:-yes}")
        self.assertEqual(found, [("REAL", "yes")])

    def test_render_example_lists_all_secrets_and_ports(self) -> None:
        spec = load_spec()
        defaults = {"BIND_ADDR": "127.0.0.1", "MYSQL_PORT": "3306"}
        text = envfile.render_example(spec, defaults)
        for name in spec.secret_names:
            self.assertIn(f"{name}=", text)
        self.assertIn("# MYSQL_PORT=3306", text)
        self.assertIn("# BIND_ADDR=127.0.0.1", text)


class EnvFileCleanBehaviorTest(unittest.TestCase):
    def test_compose_var_defaults_has_no_hardcoded_resurrection(self) -> None:
        raw_cfg = {"services": {"svc": {"ports": ["${ONLY_IN_COMPOSE:-1234}:80"]}}}
        with patch.object(envfile, "compose_config", return_value=raw_cfg):
            got = envfile.compose_var_defaults()
        self.assertEqual(got, {"ONLY_IN_COMPOSE": "1234"})

    def test_write_atomic_does_not_clear_compose_cache_but_init_env_does(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / ".env.example"
            with patch.object(envfile, "clear_config_cache") as m_clear:
                envfile.write_atomic(target, "A=1\n", 0o644)
                m_clear.assert_not_called()
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)

            env_target = Path(td) / ".env"
            with (
                patch.object(envfile, "DOTENV_PATH", env_target),
                patch.object(envfile, "clear_config_cache") as m_clear,
            ):
                envfile.init_env(load_spec())
                m_clear.assert_called_once()

    def test_write_atomic_fchmod_failure_closes_fd_and_removes_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / ".env"
            with (
                patch("os.fchmod", side_effect=OSError("denied")),
                self.assertRaises(DevError),
            ):
                envfile.write_atomic(target, "A=1\n", 0o600)
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_known_default_warning_does_not_echo_value(self) -> None:
        s = SecretSpec(name="MYSQL_ROOT_PASSWORD", min_length=12)
        reason = weak_secret_reason("security", s)
        self.assertIsNotNone(reason)
        assert reason is not None
        self.assertNotIn("security", reason)


if __name__ == "__main__":
    unittest.main()
