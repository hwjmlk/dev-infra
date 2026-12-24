"""回归测试：P0 正确性/安全边界、端口变量匹配、规格校验与事务行为。"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import cast

from devinfra.adapters.compose_cli import SubprocessCompose
from devinfra.adapters.runtime_probe import LocalRuntimeProbe
from devinfra.app import lifecycle, query, rotation
from devinfra.app.doctor import run_doctor_outcome
from devinfra.app.observation import collect_observation
from devinfra.app.port_links import apply_port_fixes
from devinfra.cli import main
from devinfra.domain.models import (
    ComposeModel,
    ContainerInfo,
    PortBinding,
    PortVarSpec,
    ServiceModel,
)
from devinfra.domain.policy import PolicyMode, PolicyRequest, evaluate_policy
from devinfra.domain.specs import SpecSchemaError, load_spec, parse_spec
from devinfra.domain.values import Severity
from devinfra.errors import DaemonError, DevError, PreflightError
from tests.helpers import make_ctx, make_model, make_observation, make_settings, repo_spec


def _strong_for(service: str) -> dict[str, str]:
    sp = repo_spec()
    out: dict[str, str] = {}
    for sec in sp.required_secrets_for([service]):
        vspec = sp.vars[sec]
        if vspec.base64_min_bytes:
            out[sec] = base64.b64encode(os.urandom(48)).decode("ascii")
        else:
            out[sec] = f"Zk9{len(sec)}qQ7xR4mN2pL8vB6cXz{sum(ord(c) for c in sec) % 97}"
    out["BIND_ADDR"] = "127.0.0.1"
    return out


class ProbeErrorBoundaryTests(unittest.TestCase):
    def test_probe_containers_raises_daemon_error_on_docker_failure(self) -> None:
        probe = LocalRuntimeProbe()

        def fake_run(
            argv: list[str],
            timeout: float = 10.0,
            *,
            stdin_text: str | None = None,
            env: dict[str, str] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            _ = (argv, timeout, stdin_text, env)
            return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="daemon down")

        probe._run = fake_run  # type: ignore[method-assign]
        with self.assertRaises(DaemonError):
            probe.containers("dev-infra")

    def test_probe_permission_error_wrapped_as_daemon_error(self) -> None:
        from unittest.mock import patch

        probe = LocalRuntimeProbe()
        with patch(
            "devinfra.adapters.runtime_probe.subprocess.run",
            side_effect=PermissionError("denied"),
        ):
            with self.assertRaises(DaemonError):
                probe.containers("dev-infra")

    def test_query_commands_surface_daemon_error_instead_of_absent(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, _comp, probe, _lock = make_ctx(Path(d), settings=make_settings(_strong_for("mysql")))
            probe.containers_error = "docker ps failed: daemon unreachable"
            with self.assertRaises(DaemonError):
                query.get_ps(ctx)
            with self.assertRaises(DaemonError):
                query.get_urls(ctx, show_all=True)
            with self.assertRaises(DaemonError):
                query.get_diff(ctx)

    def test_inspect_daemon_failure_is_not_swallowed(self) -> None:
        probe = LocalRuntimeProbe()

        def fake_run(
            argv: list[str],
            timeout: float = 10.0,
            *,
            stdin_text: str | None = None,
            env: dict[str, str] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            _ = (timeout, stdin_text, env)
            if argv[:2] == ["docker", "ps"]:
                return subprocess.CompletedProcess(
                    args=argv,
                    returncode=0,
                    stdout="mysql\trunning\tUp 1m\t127.0.0.1:3306->3306/tcp\tp-mysql-1\tabcdef123456\n",
                    stderr="",
                )
            if argv[:2] == ["docker", "inspect"]:
                return subprocess.CompletedProcess(
                    args=argv,
                    returncode=1,
                    stdout="",
                    stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
                )
            raise AssertionError(f"unexpected argv: {argv}")

        probe._run = fake_run  # type: ignore[method-assign]
        with self.assertRaises(DaemonError):
            probe.containers("dev-infra")

    def test_image_inspect_daemon_failure_is_not_swallowed(self) -> None:
        probe = LocalRuntimeProbe()

        def fake_run(
            argv: list[str],
            timeout: float = 10.0,
            *,
            stdin_text: str | None = None,
            env: dict[str, str] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            _ = (argv, timeout, stdin_text, env)
            return subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="Cannot connect to the Docker daemon"
            )

        probe._run = fake_run  # type: ignore[method-assign]
        with self.assertRaises(DaemonError):
            probe.image_ids(["mysql:8.4.13"])
        with self.assertRaises(DaemonError):
            probe.image_volumes(["mysql:8.4.13"])

    def test_cli_ps_daemon_error_returns_exit4_json_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, _comp, probe, _lock = make_ctx(Path(d), settings=make_settings(_strong_for("mysql")))
            probe.containers_error = "docker ps failed: daemon unreachable"
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["ps", "--json"], process_env={}, ctx_factory=lambda _r: ctx)
            self.assertEqual(rc, 4)
            payload = json.loads(out.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], "daemon_unavailable")


class ArgParseContractTests(unittest.TestCase):
    def test_argparse_error_with_json_flag_emits_envelope(self) -> None:
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(["--json", "up", "--not-a-flag"], ctx_factory=lambda _r: self.fail("不应创建 ctx"))
        self.assertEqual(rc, 2)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage_error")
        self.assertEqual(payload["command"], "up")
        self.assertIn("not-a-flag", payload["error"]["message"])

    def test_argparse_error_with_output_json_after_subcommand(self) -> None:
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(["up", "--output", "json", "--not-a-flag"], ctx_factory=lambda _r: self.fail("no ctx"))
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "usage_error")

    def test_argparse_error_with_stream_emits_result_line(self) -> None:
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(
                ["up", "--stream", "jsonl", "--not-a-flag"],
                ctx_factory=lambda _r: self.fail("no ctx"),
            )
        self.assertEqual(rc, 2)
        lines = [ln for ln in out.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[-1])
        self.assertEqual(payload["type"], "result")
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage_error")
        self.assertEqual(payload["command"], "up")

    def test_restart_rejects_recreate_only_flags_without_recreate(self) -> None:
        for flag in ("--force", "--auto-fix-ports"):
            with self.subTest(flag=flag):
                out, err = StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = main(
                        ["restart", "mysql", flag],
                        ctx_factory=lambda _r: self.fail("参数校验应在创建 ctx 前失败"),
                    )
                self.assertEqual(rc, 2)
                self.assertIn("--recreate", err.getvalue())

    def test_help_unknown_topic_is_usage_error_not_traceback(self) -> None:
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(["help", "nosuch"])
        self.assertEqual(rc, 2)
        self.assertIn("未知帮助主题", err.getvalue())
        self.assertEqual(out.getvalue(), "")

    def test_help_unknown_topic_with_json_emits_envelope(self) -> None:
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(["--json", "help", "nosuch"])
        self.assertEqual(rc, 2)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage_error")
        self.assertEqual(payload["command"], "help")


class SecretArgvTests(unittest.TestCase):
    def test_exec_in_container_passes_secret_via_env_not_argv(self) -> None:
        probe = LocalRuntimeProbe()
        captured: list[tuple[list[str], dict[str, str] | None]] = []

        def fake_run(
            argv: list[str],
            timeout: float = 10.0,
            *,
            stdin_text: str | None = None,
            env: dict[str, str] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            _ = (timeout, stdin_text)
            captured.append((list(argv), env))
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout="1\n", stderr="")

        probe._run = fake_run  # type: ignore[method-assign]
        secret = "SuperSecretPw123456789"
        res = probe.exec_in_container(
            "mysql-c", ["mysql", "-uroot", "-e", "SELECT 1"], env={"MYSQL_PWD": secret}
        )
        self.assertEqual(res.returncode, 0)
        argv, env = captured[0]
        self.assertNotIn(secret, " ".join(argv))
        self.assertIn("MYSQL_PWD", argv)
        self.assertEqual(env, {"MYSQL_PWD": secret})


class PortVarMatchingTests(unittest.TestCase):
    def test_port_var_for_requires_exact_service_match(self) -> None:
        services = {
            "a": ServiceModel(
                name="a",
                image="x:1",
                memory=1,
                ports=(PortBinding(container_port=9000, host_port=19000),),
            ),
            "b": ServiceModel(
                name="b",
                image="y:1",
                memory=1,
                ports=(PortBinding(container_port=9000, host_port=29000),),
            ),
        }
        model = ComposeModel(
            project="p",
            services=services,
            port_vars=(PortVarSpec(var="A_PORT", service="a", container_port=9000, default_port=19000),),
        )
        self.assertIsNotNone(model.port_var_for("a", 9000))
        self.assertIsNone(model.port_var_for("b", 9000))


class AutoFixPortsTests(unittest.TestCase):
    def _mismatched_nacos_ctx(self, root: Path) -> tuple[object, ComposeModel]:
        base = make_model(["nacos"])
        svc = base.services["nacos"]
        new_svc = replace(
            svc,
            ports=(
                PortBinding(container_port=8848, host_port=14384),
                PortBinding(container_port=9848, host_port=9848),
            ),
        )
        services = dict(base.services)
        services["nacos"] = new_svc
        model = replace(base, services=services)
        return model, base

    def test_apply_port_fixes_refuses_without_dotenv(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            model, _ = self._mismatched_nacos_ctx(Path(d))
            ctx, *_ = make_ctx(
                Path(d),
                model=model,
                settings=make_settings(_strong_for("nacos")),
                with_dotenv=False,
            )
            with self.assertRaises(DevError) as cm:
                apply_port_fixes(ctx)
            self.assertEqual(cm.exception.code, "dotenv_missing")
            self.assertFalse(ctx.env_store.dotenv_exists())

    def test_up_dry_run_previews_auto_fixed_ports_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            model, _ = self._mismatched_nacos_ctx(Path(d))
            ctx, _comp, _probe, _lock = make_ctx(
                Path(d), model=model, settings=make_settings(_strong_for("nacos"))
            )
            before = ctx.env_store.read_text()
            res = lifecycle.up(ctx, ["nacos"], dry_run=True, auto_fix_ports=True)
            self.assertTrue(res.dry_run)
            self.assertEqual(res.auto_fixed_ports, ("NACOS_GRPC_PORT",))
            self.assertEqual(ctx.env_store.read_text(), before)


class PostcheckAndRotationTests(unittest.TestCase):
    def test_postcheck_rejects_starting_health(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, probe, _lock = make_ctx(
                Path(d), settings=make_settings(_strong_for("mysql"))
            )
            # 模拟 up 后容器仍处于 starting 健康态
            original_apply = comp._apply_to_probe

            def apply_starting(plan: object) -> None:
                original_apply(plan)  # type: ignore[arg-type]
                probe.items = [
                    replace(c, status="Up (health: starting)") if c.service == "mysql" else c
                    for c in probe.items
                ]

            comp._apply_to_probe = apply_starting  # type: ignore[method-assign]
            with self.assertRaises(DevError) as cm:
                lifecycle.up(ctx, ["mysql"])
            self.assertEqual(getattr(cm.exception, "code", ""), "compose_exec_failed")
            report = getattr(cm.exception, "report", None)
            self.assertIsNotNone(report)
            self.assertTrue(any("starting" in d.issue for d in report.diagnosis))

    def test_rotation_preflight_blocks_before_sql_and_env_change(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            pw = "InitMySqlRootPw123456789"
            model = make_model(["mysql"])
            cname = f"{model.project}-mysql-1"
            settings = make_settings({"MYSQL_ROOT_PASSWORD": pw})
            containers = [
                ContainerInfo(
                    service="mysql",
                    state="running",
                    status="Up (healthy)",
                    name=cname,
                    ports={3306: 3306},
                )
            ]
            ctx, _comp, probe, _lock = make_ctx(
                Path(d), model=model, settings=settings, containers=containers
            )
            probe.db_passwords = {cname: pw}
            probe.mem_total = 100 * 1024 * 1024  # 预算 90m < mysql 512m，触发预检阻断
            before = ctx.env_store.read_text()
            with self.assertRaises(PreflightError):
                rotation.rotate_secret(ctx, "mysql")
            self.assertEqual(probe.exec_calls, [])
            self.assertEqual(ctx.env_store.read_text(), before)
            self.assertEqual(probe.db_passwords[cname], pw)


class SpecValidationTests(unittest.TestCase):
    def test_uri_endpoint_requires_scheme(self) -> None:
        raw = {
            "services": {
                "mysql": {
                    "endpoints": [{"kind": "uri", "container_port": 3306}],
                }
            }
        }
        with self.assertRaises(SpecSchemaError):
            parse_spec(raw)

    def test_credential_var_must_be_in_required_secrets(self) -> None:
        raw = {
            "vars": {"P": {"kind": "secret"}},
            "services": {
                "mysql": {"required_secrets": [], "credential_var": "P"},
            },
        }
        with self.assertRaises(SpecSchemaError):
            parse_spec(raw)

    def test_spec_integrity_reports_unlisted_referenced_secret(self) -> None:
        spec = load_spec(Path(__file__).resolve().parent.parent / "spec.toml")
        model = make_model(["mysql"])
        svc = replace(model.services["mysql"], referenced_vars=frozenset({"MYSQL_ROOT_PASSWORD"}))
        services = dict(model.services)
        services["mysql"] = svc
        model = replace(model, services=services)
        # 用最小 spec 覆盖 mysql 且 required_secrets 为空，模拟 compose 引用未登记
        from devinfra.domain.specs import ServiceSpec, Spec

        raw_spec = Spec(
            vars=spec.vars,
            slots=spec.slots,
            allow_latest=spec.allow_latest,
            services={"mysql": ServiceSpec(name="mysql")},
        )
        obs = make_observation(
            spec=raw_spec,
            model=model,
            settings=make_settings(_strong_for("mysql")),
        )
        codes = [f.code for f in evaluate_policy(obs, PolicyRequest(mode=PolicyMode.DOCTOR))]
        self.assertIn("spec.required_secrets", codes)


class RealModelTests(unittest.TestCase):
    def test_compose_project_name_matches_model_project(self) -> None:
        root = Path(__file__).resolve().parent.parent
        spec = load_spec(root / "spec.toml")
        compose = SubprocessCompose(root, spec)
        self.assertEqual(compose.project_name, compose.model().project)


class VolumeGuardTests(unittest.TestCase):
    def _service(self, **kwargs: object) -> ServiceModel:
        base: dict[str, object] = {
            "name": "mysql",
            "image": "mysql:8.4.13",
            "memory": 1024,
            "ports": (PortBinding(container_port=3306, host_port=3306),),
        }
        base.update(kwargs)
        return ServiceModel(**base)  # type: ignore[arg-type]

    def test_model_parses_anonymous_and_covered_mounts(self) -> None:
        from devinfra.domain.models import build_compose_model

        interp = {
            "name": "p",
            "services": {
                "a": {
                    "image": "img:1",
                    "mem_limit": 1024,
                    "volumes": [
                        {"type": "volume", "target": "/anon"},
                        {"type": "volume", "source": "named", "target": "/data"},
                        {"type": "bind", "source": "/host", "target": "/cfg"},
                    ],
                    "tmpfs": ["/tmp", "/run:size=1m"],
                }
            },
        }
        model = build_compose_model(interp)
        svc = model.services["a"]
        self.assertEqual(svc.anonymous_volumes, ("/anon",))
        self.assertEqual(svc.mount_targets, frozenset({"/data", "/cfg", "/tmp", "/run"}))

    def test_rule_blocks_uncovered_image_volume(self) -> None:
        model = make_model(["mysql"])
        svc = replace(model.services["mysql"], mount_targets=frozenset())
        services = dict(model.services)
        services["mysql"] = svc
        model = replace(model, services=services)
        obs = make_observation(
            model=model,
            settings=make_settings(_strong_for("mysql")),
            image_volumes={"mysql:8.4.13": ("/var/lib/mysql",)},
        )
        findings = evaluate_policy(obs, PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",)))
        hits = [f for f in findings if f.code == "volume.anonymous"]
        self.assertEqual(len(hits), 1)
        self.assertIn("/var/lib/mysql", hits[0].message)
        self.assertEqual(hits[0].severity, Severity.FAIL)

    def test_rule_passes_when_image_volume_covered_by_named_or_tmpfs(self) -> None:
        model = make_model(["mysql"])
        svc = replace(model.services["mysql"], mount_targets=frozenset({"/var/lib/mysql"}))
        services = dict(model.services)
        services["mysql"] = svc
        model = replace(model, services=services)
        obs = make_observation(
            model=model,
            settings=make_settings(_strong_for("mysql")),
            image_volumes={"mysql:8.4.13": ("/var/lib/mysql",)},
        )
        findings = evaluate_policy(obs, PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",)))
        self.assertIn("volume.ok", {f.code for f in findings})
        self.assertNotIn("volume.anonymous", {f.code for f in findings})

    def test_rule_blocks_declared_anonymous_volume_and_warns_runtime(self) -> None:
        model = make_model(["mysql"])
        svc = replace(
            model.services["mysql"],
            mount_targets=frozenset({"/var/lib/mysql"}),
            anonymous_volumes=("/cache",),
        )
        services = dict(model.services)
        services["mysql"] = svc
        model = replace(model, services=services)
        containers = (
            ContainerInfo(
                service="mysql",
                state="running",
                status="Up (healthy)",
                name="test-proj-mysql-1",
                ports={3306: 3306},
                anonymous_volumes=("/legacy-anon",),
            ),
        )
        obs = make_observation(
            model=model,
            settings=make_settings(_strong_for("mysql")),
            containers=containers,
            image_volumes={"mysql:8.4.13": ("/var/lib/mysql",)},
        )
        findings = evaluate_policy(obs, PolicyRequest(mode=PolicyMode.DOCTOR))
        codes = {f.code for f in findings}
        self.assertIn("volume.anonymous", codes)
        self.assertIn("volume.anonymous_runtime", codes)
        anon = [f for f in findings if f.code == "volume.anonymous"]
        self.assertIn("/cache", anon[0].message)

    def test_volume_probe_failure_warns_instead_of_passing(self) -> None:
        model = make_model(["mysql"])
        obs = make_observation(
            model=model,
            settings=make_settings(_strong_for("mysql")),
            image_volumes_error="docker image inspect failed: daemon unavailable",
        )
        findings = evaluate_policy(obs, PolicyRequest(mode=PolicyMode.DOCTOR))
        codes = {f.code for f in findings}
        self.assertIn("volume.unknown", codes)
        self.assertNotIn("volume.ok", codes)

    def test_parse_image_volumes_handles_null_and_invalid(self) -> None:
        from devinfra.adapters.runtime_probe import parse_image_volumes

        self.assertEqual(parse_image_volumes("null"), ())
        self.assertEqual(parse_image_volumes(""), ())
        self.assertEqual(parse_image_volumes("not-json"), ())
        self.assertEqual(
            parse_image_volumes('{"/var/lib/mysql":{}, "/data":{}}'),
            ("/data", "/var/lib/mysql"),
        )

    def test_probe_image_volumes_batch_and_single_fallback(self) -> None:
        probe = LocalRuntimeProbe()
        calls: list[list[str]] = []

        def fake_run(
            argv: list[str],
            timeout: float = 10.0,
            *,
            stdin_text: str | None = None,
            env: dict[str, str] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            _ = (timeout, stdin_text, env)
            calls.append(list(argv))
            if len(argv) > 6:  # 批量 inspect 成功
                return subprocess.CompletedProcess(
                    args=argv,
                    returncode=0,
                    stdout='{"/data":{}}\nnull\n',
                    stderr="",
                )
            ref = argv[3]
            if ref == "missing:1":
                return subprocess.CompletedProcess(args=argv, returncode=1, stdout="", stderr="no such image")
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout="null\n", stderr="")

        probe._run = fake_run  # type: ignore[method-assign]
        got = probe.image_volumes(["a:1", "b:1"])
        self.assertEqual(got, {"a:1": ("/data",), "b:1": ()})

        calls.clear()
        # 批量失败时逐个回退，未 pull 的镜像被省略
        def fake_batch_fail(
            argv: list[str],
            timeout: float = 10.0,
            *,
            stdin_text: str | None = None,
            env: dict[str, str] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            _ = (timeout, stdin_text, env)
            calls.append(list(argv))
            if "missing:1" in argv:
                return subprocess.CompletedProcess(args=argv, returncode=1, stdout="", stderr="no such image")
            if len(argv) > 6:
                return subprocess.CompletedProcess(args=argv, returncode=1, stdout="", stderr="no such image")
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout="null\n", stderr="")

        probe._run = fake_batch_fail  # type: ignore[method-assign]
        got2 = probe.image_volumes(["ok:1", "missing:1"])
        self.assertEqual(got2, {"ok:1": ()})

    def test_real_compose_has_no_anonymous_volume_config(self) -> None:
        root = Path(__file__).resolve().parent.parent
        spec = load_spec(root / "spec.toml")
        model = SubprocessCompose(root, spec).model()
        offenders = {n: s.anonymous_volumes for n, s in model.services.items() if s.anonymous_volumes}
        self.assertEqual(offenders, {})


if __name__ == "__main__":
    unittest.main()
