"""纯 Plan 构造：ExecutionPlan 直接携带 Step（含 argv/超时/显式服务范围）。

dry-run 预览与实际执行共用同一份 Step.argv 与 Step.timeout，保证预览即所得。
Plan.services 自述服务集合即 Compose 实际显式作用集合（up 传完整闭包并加 --no-deps）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .models import ComposeModel
from .selection import dependency_closure, expand_targets, profiles_for, reverse_dependents


@dataclass(frozen=True)
class Step:
    action: str
    argv: list[str]
    timeout: float | None
    services: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExecutionPlan:
    steps: tuple[Step, ...]
    services: tuple[str, ...] = ()
    postcheck: bool = False
    profiles: tuple[str, ...] = ()
    recreate: bool = False


# ==================== 流式执行事件 ====================


@dataclass(frozen=True)
class StepStarted:
    index: int
    total: int
    action: str
    argv: list[str]


@dataclass(frozen=True)
class OutputLine:
    index: int
    stream: str  # "stdout" | "stderr"
    line: str


@dataclass(frozen=True)
class StepFinished:
    index: int
    action: str
    returncode: int
    status: str  # succeeded / failed / unknown
    duration_ms: int


ExecutionEvent = StepStarted | OutputLine | StepFinished


# ==================== 报告与诊断 ====================


@dataclass(frozen=True)
class DiagnosisEntry:
    """后置验证或失败时的结构化诊断（log_tail 已脱敏）。"""

    service: str
    issue: str
    log_tail: str = ""


@dataclass(frozen=True)
class StepReport:
    action: str
    argv: list[str]
    returncode: int
    duration_ms: int
    stderr_tail: str = ""
    status: str = "succeeded"  # succeeded / failed / unknown


@dataclass(frozen=True)
class ExecutionReport:
    status: str = "succeeded"  # succeeded / failed / partially_applied / unknown
    steps: list[StepReport] = field(default_factory=list)
    dry_run: bool = False
    diagnosis: list[DiagnosisEntry] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "succeeded" or self.dry_run


def compose_base_argv(
    root: Path, profiles: tuple[str, ...] | list[str] = (), progress: bool = True
) -> list[str]:
    argv = ["docker", "compose"]
    if progress:
        argv += ["--progress", "plain"]
    argv += ["-f", str(root / "compose.yaml"), "--project-directory", str(root)]
    for p in profiles:
        argv += ["--profile", p]
    return argv


# ==================== 计划构造函数 ====================


def build_up_plan(
    root: Path,
    model: ComposeModel,
    targets: list[str] | tuple[str, ...],
    timeout: int,
    *,
    recreate: bool = False,
) -> ExecutionPlan:
    if timeout <= 0:
        raise ValueError("--wait-timeout 必须是正整数")
    selected = tuple(dependency_closure(model, expand_targets(model, targets)))
    profiles = tuple(profiles_for(model, list(selected)))
    argv = compose_base_argv(root, profiles) + [
        "up",
        "-d",
        "--no-deps",
        "--wait",
        "--wait-timeout",
        str(timeout),
    ]
    if recreate:
        argv.append("--force-recreate")
    argv += list(selected)
    step = Step(
        action="up --force-recreate" if recreate else "up",
        argv=argv,
        timeout=float(timeout + 180),
        services=selected,
    )
    return ExecutionPlan(
        steps=(step,), services=selected, postcheck=True, profiles=profiles, recreate=recreate
    )


def grace_for(model: ComposeModel, services: list[str] | tuple[str, ...]) -> int:
    """取选中服务 stop_grace_period 的最大值（无声明时默认 20s）。"""
    graces = [model.services[s].stop_grace_period for s in services if s in model.services]
    return max(graces) if graces else 20


def build_teardown_plan(
    root: Path,
    model: ComposeModel,
    targets: list[str] | tuple[str, ...],
    running: list[str] | tuple[str, ...],
    force: bool,
    mode: str,
) -> ExecutionPlan:
    if mode not in ("down", "stop"):
        raise ValueError(f"未知拆除模式：{mode}")
    grace = 20 if not targets else grace_for(model, expand_targets(model, targets))
    base = compose_base_argv(root, ("*",))
    stop_step = Step(
        action=f"stop -t {grace}",
        argv=base + ["stop", "-t", str(grace)],
        timeout=float(grace + 60),
        services=(),
    )
    if not targets:
        if mode == "down":
            step = Step(action="down", argv=base + ["down", "--remove-orphans"], timeout=120.0)
        else:
            step = Step(
                action=stop_step.action, argv=stop_step.argv, timeout=stop_step.timeout, services=()
            )
        return ExecutionPlan(steps=(step,))

    selected = expand_targets(model, targets)
    sel_t = tuple(selected)
    dependents = reverse_dependents(model, selected, running)
    verb = "移除" if mode == "down" else "停止"
    if dependents and not force:
        raise ValueError(
            f"以下运行中服务依赖将被{verb}的服务：{', '.join(dependents)}"
            + f"\n先停止它们，或加 --force 强制{verb}"
        )
    stop_selected = Step(
        action=stop_step.action,
        argv=base + ["stop", "-t", str(grace), *sel_t],
        timeout=float(grace + 60),
        services=sel_t,
    )
    if mode == "down":
        # 优雅停止（SIGTERM + 超时预算）后再移除容器，绝不 rm -s 强杀数据库
        rm_step = Step(action="rm", argv=base + ["rm", "-f", *sel_t], timeout=120.0, services=sel_t)
        return ExecutionPlan(steps=(stop_selected, rm_step), services=sel_t)
    return ExecutionPlan(steps=(stop_selected,), services=sel_t)


def build_restart_plan(
    root: Path,
    model: ComposeModel,
    services: list[str] | tuple[str, ...],
    recreate: bool,
    timeout: int,
) -> ExecutionPlan:
    if timeout <= 0:
        raise ValueError("--wait-timeout 必须是正整数")
    expanded = expand_targets(model, services)
    if recreate:
        return build_up_plan(root, model, expanded, timeout, recreate=True)
    sel_t = tuple(expanded)
    base = compose_base_argv(root, ("*",))
    step = Step(action="restart", argv=base + ["restart", *expanded], timeout=120.0, services=sel_t)
    return ExecutionPlan(steps=(step,), services=sel_t)


def build_pull_plan(
    root: Path, model: ComposeModel, targets: list[str] | tuple[str, ...]
) -> ExecutionPlan:
    selected = tuple(expand_targets(model, targets)) if targets else tuple(sorted(model.services))
    base = compose_base_argv(root, ("*",))
    step = Step(action="pull", argv=base + ["pull", *selected], timeout=3600.0, services=selected)
    return ExecutionPlan(steps=(step,), services=selected)


def build_clean_plan(root: Path) -> ExecutionPlan:
    base = compose_base_argv(root, ("*",))
    step = Step(action="down -v", argv=base + ["down", "-v", "--remove-orphans"], timeout=120.0)
    return ExecutionPlan(steps=(step,))
