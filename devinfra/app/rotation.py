"""在线凭据轮换用例：SQL 改密 → 写 .env → 重建 → 验证，失败按 LIFO 原语栈回滚。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from ..domain.dotenv import EnvDocument
from ..domain.models import ComposeModel
from ..domain.planner import build_up_plan
from ..domain.policy import (
    PolicyMode,
    PolicyRequest,
    blocking_findings,
    evaluate_policy,
)
from ..domain.settings import redact_secrets, weak_secret_reason
from ..errors import DevError, PreflightError, UsageError
from ..ports import CmdResult
from .context import AppContext
from .lifecycle import EventCallback, verify_containers_healthy
from .observation import collect_observation
from .secrets import format_env_value, generate_secret_for

# ==================== 在线凭据轮换（SQL 改密 -> .env -> 重建 -> 验证/回滚） ====================


class CredentialRotator(Protocol):
    """服务凭据轮换策略：验证、改密 SQL 与容器内执行方式。"""

    var_name: str

    def auth_ok(
        self, ctx: AppContext, container_name: str, password: str
    ) -> bool | None: ...

    def change_password(
        self,
        ctx: AppContext,
        container_name: str,
        current_password: str,
        new_password: str,
    ) -> CmdResult: ...


@dataclass(frozen=True)
class RotationResult:
    service: str
    var: str
    dry_run: bool = False
    steps: tuple[str, ...] = ()
    note: str = ""


def _sql_literal(value: str) -> str:
    """模式无关的 SQL 字符串字面量：会话强制 NO_BACKSLASH_ESCAPES，单引号按 SQL 标准双写。"""
    return "'" + value.replace("'", "''") + "'"


def _mysql_alter_sql(new_pw: str) -> str:
    lit = _sql_literal(new_pw)
    return (
        "SET SESSION sql_mode = CONCAT(@@sql_mode, ',NO_BACKSLASH_ESCAPES');\n"
        + f"ALTER USER IF EXISTS 'root'@'%' IDENTIFIED BY {lit};\n"
        + f"ALTER USER IF EXISTS 'root'@'localhost' IDENTIFIED BY {lit};\n"
    )


class _MysqlRotator:
    var_name = "MYSQL_ROOT_PASSWORD"

    def auth_ok(self, ctx: AppContext, container_name: str, password: str) -> bool | None:
        return ctx.probe.credential_auth_ok("mysql", container_name, password)

    def change_password(
        self,
        ctx: AppContext,
        container_name: str,
        current_password: str,
        new_password: str,
    ) -> CmdResult:
        return ctx.probe.exec_in_container(
            container_name,
            ["mysql", "-uroot", "--batch"],
            env={"MYSQL_PWD": current_password},
            stdin_text=_mysql_alter_sql(new_password),
            timeout=30.0,
        )


ROTATORS: dict[str, CredentialRotator] = {
    "mysql": _MysqlRotator(),
}
ROTATABLE_VARS: dict[str, str] = {name: r.var_name for name, r in ROTATORS.items()}


def rotate_secret(
    ctx: AppContext,
    service: str,
    *,
    new_password: str = "",
    old_password: str = "",
    timeout: int = 300,
    dry_run: bool = False,
    on_event: EventCallback | None = None,
) -> RotationResult:
    rotator = ROTATORS.get(service)
    if rotator is None:
        raise UsageError(
            f"暂不支持在线轮换服务 {service} 的凭据（当前支持：{', '.join(sorted(ROTATORS))}）"
        )
    var_name = rotator.var_name
    vspec = ctx.spec.vars.get(var_name)
    if vspec is None:
        raise UsageError(f"spec.toml 未声明密钥变量 {var_name}")

    target_pw = new_password or generate_secret_for(vspec)
    reason = weak_secret_reason(target_pw, vspec)
    if reason:
        raise UsageError(f"新密码不满足强度规则：{reason}")

    with ctx.lock.lock(f"rotate-secret {service}", shared=dry_run):
        ctx.compose.invalidate_cache()
        try:
            model: ComposeModel = ctx.compose.model()
        except DevError as exc:
            raise DevError(
                f"无法读取 compose 配置：{exc}", code=exc.code, exit_code=exc.exit_code
            ) from None
        if service not in model.services:
            raise UsageError(f"未知服务：{service}")
        if ctx.process_env.get(var_name):
            raise DevError(
                f"进程环境变量 {var_name} 优先级高于 .env，直接轮换会导致重建后的容器仍读到进程旧值；"
                + f"请先 unset {var_name}（或新开终端/清理环境）后再执行 rotate-secret",
                code="env_var_overridden",
            )
        if not ctx.env_store.dotenv_exists():
            raise DevError("缺少 .env，请先运行 ./dev init", code="dotenv_missing")

        raw_env_before = ctx.env_store.read_text()
        settings = ctx.compose.settings()
        old_sec = settings.get_secret(var_name)
        old_pw = old_password or (old_sec.expose() if old_sec is not None else "")
        if not old_pw:
            raise DevError(
                f".env 中没有 {var_name}，请用 --old-password 显式指定当前库内密码",
                code="missing_old_password",
            )
        if old_pw == target_pw:
            raise UsageError("新密码与旧密码相同，无需轮换")

        running_containers = ctx.probe.containers(model.project)
        running_c = next(
            (c for c in running_containers if c.service == service and c.running), None
        )
        if running_c is None or not running_c.name:
            raise DevError(
                f"{service} 未在运行，无法在线轮换（仅改文件可用 ./dev init --force --rotate-secrets）",
                code="service_not_running",
            )
        cname = running_c.name

        if dry_run:
            return RotationResult(
                service=service,
                var=var_name,
                dry_run=True,
                steps=(
                    f"验证旧密码可登录 {cname}（执行 SELECT 1 鉴权查询）",
                    f"容器内执行 ALTER USER（root@'%' / root@'localhost'）改为新{var_name}",
                    "原子写回 .env（0600）并使 compose 缓存失效",
                    f"按新 .env 重建 {service} 容器并等待健康（同步容器内 MYSQL_ROOT_PASSWORD 与健康检查）",
                    "验证新密码登录成功；任一步失败则回滚 .env 与原数据库密码",
                ),
                note="--dry-run 仅展示步骤，未修改任何配置与数据",
            )

        # 1. 旧密码验证（改任何数据之前）
        if rotator.auth_ok(ctx, cname, old_pw) is not True:
            raise DevError(
                "当前提供的旧密码无法登录运行中的 MySQL（已中止，未修改 .env 或数据库）；"
                + "如 .env 密码本身就不对，请用 --old-password 指定真实旧密码",
                code="rotation_auth_failed",
            )

        # 2. 预先构建重建计划与启动前预检（失败时尚未触碰数据库与 .env）
        plan = build_up_plan(ctx.root, model, (service,), timeout, recreate=True)
        req = PolicyRequest(mode=PolicyMode.PREFLIGHT, services=plan.services)
        # 轮换的目的就是替换弱/旧密码，因此旧密钥强度不应阻断轮换；其余预检照常执行。
        blocking = [
            f
            for f in blocking_findings(evaluate_policy(collect_observation(ctx, req), req))
            if f.code != "secret.strength"
        ]
        if blocking:
            raise PreflightError("密码轮换前检查未通过", blocking)
        steps_done = ["旧密码验证通过"]

        def current_container_name() -> str:
            try:
                cs = ctx.probe.containers(model.project)
            except DevError:
                return cname
            cur = next((c for c in cs if c.service == service and c.running), None)
            return cur.name if (cur and cur.name) else cname

        def undo_env() -> str | None:
            try:
                ctx.env_store.write_env_atomic(raw_env_before)
                ctx.compose.invalidate_cache()
            except (OSError, DevError) as exc:
                return f"写回 .env 失败：{exc}"
            if ctx.env_store.read_text() != raw_env_before:
                return ".env 回写内容与原文不一致"
            return None

        def undo_db() -> str | None:
            cur_name = current_container_name()
            rb = rotator.change_password(ctx, cur_name, target_pw, old_pw)
            if rb.returncode != 0:
                err = redact_secrets((rb.stderr or rb.stdout).strip(), [old_pw, target_pw])
                return f"ALTER USER 失败：{err}"
            if rotator.auth_ok(ctx, cur_name, old_pw) is not True:
                return "旧密码登录回验未通过"
            return None

        def resync_container() -> str | None:
            report = ctx.compose.execute(plan, dry_run=False)
            if not report.ok:
                return f"重建容器失败（status={report.status}）"
            diag = verify_containers_healthy(ctx, model.project, (service,))
            return diag[0].issue if diag else None

        # 可逆原语按变更顺序入栈，失败时逆序（LIFO）出栈：先恢复 .env 原文，再改回库内旧密码并回验。
        # SQL 改密也放进 try：一旦库内密码已改，后续任何失败都必须进入回滚流程。
        undo: list[tuple[str, Callable[[], str | None]]] = []
        rebuild_attempted = False
        db_changed = False
        try:
            # 3. 容器内在线改 SQL
            r = rotator.change_password(ctx, cname, old_pw, target_pw)
            if r.returncode != 0:
                err = redact_secrets((r.stderr or r.stdout).strip(), [old_pw, target_pw])
                raise DevError(
                    f"数据库内 ALTER USER 失败（.env 未改动，无需回滚）：{err}",
                    code="rotation_sql_failed",
                    exit_code=5,
                )
            db_changed = True
            undo.append(("库内密码改回原密码", undo_db))
            steps_done.append("数据库内 ALTER USER 成功")

            # 4. 写 .env + 重建 + 验证
            doc = EnvDocument.parse(raw_env_before)
            doc.set(var_name, format_env_value(target_pw))
            ctx.env_store.write_env_atomic(doc.render())
            undo.append(("恢复 .env 原文", undo_env))
            ctx.compose.invalidate_cache()
            steps_done.append(".env 已原子更新")

            rebuild_attempted = True
            report = ctx.compose.execute(plan, dry_run=False, on_event=on_event)
            if not report.ok:
                detail = f"status={report.status}"
                if report.status == "unknown":
                    detail += "（执行超时或中断，外部状态未知，需核实容器状态）"
                raise DevError(
                    f"容器重建未成功（{detail}）", code="rotation_recreate_failed", exit_code=5
                )
            diag = verify_containers_healthy(ctx, model.project, (service,))
            if diag:
                raise DevError(diag[0].issue, code="rotation_verify_failed", exit_code=5)

            if rotator.auth_ok(ctx, current_container_name(), target_pw) is not True:
                raise DevError("重建后新密码验证未通过", code="rotation_verify_failed", exit_code=5)
        except (DevError, OSError) as exc:
            if not db_changed:
                # SQL 改密前失败：数据库与 .env 均未改动，无需回滚
                raise
            rolled: list[str] = []
            failed: list[str] = []
            for label, fn in reversed(undo):
                uerr = fn()
                if uerr is None:
                    rolled.append(label)
                else:
                    failed.append(f"{label}（{uerr}）")
            if rebuild_attempted:
                # 容器重建回滚最后执行：用已还原的 .env 与库内旧密码重新对齐容器并验证健康
                uerr = resync_container()
                if uerr is None:
                    rolled.append("回滚重建并验证容器健康")
                else:
                    failed.append(f"回滚重建并验证容器健康（{uerr}）")
            if failed:
                raise DevError(
                    f"密钥轮换失败且回滚未完全成功：已回滚 [{'、'.join(rolled) or '无'}]；"
                    + f"未回滚 [{'、'.join(failed)}]。原始原因：{exc}",
                    code="rotation_partially_rolled_back",
                    exit_code=5,
                ) from None
            raise DevError(
                f"密钥轮换中途失败并已执行回滚（{'；'.join(rolled)}）。原始原因：{exc}",
                code="rotation_rolled_back",
                exit_code=5,
            ) from None

        return RotationResult(
            service=service,
            var=var_name,
            steps=tuple(steps_done) + ("新密码登录验证通过",),
            note="密码已在线轮换并同步数据卷/容器环境；.env 与运行容器一致",
        )
