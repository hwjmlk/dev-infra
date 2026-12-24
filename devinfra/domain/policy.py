"""声明式规则注册表与统一策略引擎（纯函数，零 IO、零中文文案）。

规则实现位于 policy_rules.py，类型定义位于 policy_types.py；本模块负责：
- 规则注册表 RULES 与适用规则筛选；
- 按规则元数据推导需要采集的观测分片；
- 构造收窄的 RuleView（目标范围裁剪、失败分片跳过、--force 豁免）。

规则元数据说明：
- modes：适用模式（doctor / preflight）；service_scope：目标集合口径（全量 / 本次目标 / 仅预检目标）。
- requires：规则需要采集的观测分片。其中 Result 型分片（MODEL/SETTINGS/CONTAINERS/RUNTIME）
  采集失败时引擎跳过该规则；NETWORK/CREDENTIALS 是尽力采集的快照数据，不阻断规则执行。
- force_waiver_code：非空时该规则可被 --force 跳过，并输出该 INFO 提示码。
引擎统一裁剪出 RuleView（view.targets 已按口径收窄），规则函数内部不写 scope_all 分支。
"""

from __future__ import annotations

from . import policy_rules as _rules
from .findings import make_finding
from .models import ComposeModel, Finding, RuntimeInfo, SettingsSnapshot
from .observation import Observation, Slice
from .policy_types import (
    ALL_MODES,
    DOCTOR_ONLY,
    PolicyMode,
    PolicyRequest,
    Rule,
    RuleView,
    ServiceScope,
)
from .values import Severity

__all__ = [
    "ALL_MODES",
    "DOCTOR_ONLY",
    "RULES",
    "PolicyMode",
    "PolicyRequest",
    "Rule",
    "RuleView",
    "ServiceScope",
    "applicable_rules",
    "blocking_findings",
    "evaluate_policy",
    "required_slices",
]


# ==================== 声明式规则注册表 ====================

RULES: tuple[Rule, ...] = (
    Rule(check=_rules._check_runtime, requires=frozenset({Slice.RUNTIME})),
    # MODEL 已由 invariants/images/ports 等规则统一采集；compose_model 读取 obs.model.error 报告失败原因
    Rule(check=_rules._check_compose_model),
    Rule(check=_rules._check_env_files, modes=DOCTOR_ONLY),
    Rule(
        check=_rules._check_secrets,
        service_scope=ServiceScope.TARGET,
        requires=frozenset({Slice.SETTINGS}),
    ),
    Rule(check=_rules._check_hosts, requires=frozenset({Slice.SETTINGS})),
    Rule(
        check=_rules._check_dotenv_hygiene,
        modes=DOCTOR_ONLY,
        requires=frozenset({Slice.SETTINGS}),
    ),
    Rule(
        check=_rules._check_slots,
        service_scope=ServiceScope.PREFLIGHT_ONLY,
        requires=frozenset({Slice.CONTAINERS}),
    ),
    Rule(
        check=_rules._check_invariants,
        service_scope=ServiceScope.TARGET,
        requires=frozenset({Slice.MODEL}),
    ),
    Rule(
        check=_rules._check_spec_integrity,
        modes=DOCTOR_ONLY,
        requires=frozenset({Slice.MODEL}),
    ),
    Rule(
        check=_rules._check_images,
        service_scope=ServiceScope.TARGET,
        requires=frozenset({Slice.MODEL}),
    ),
    Rule(
        check=_rules._check_volumes,
        service_scope=ServiceScope.TARGET,
        requires=frozenset({Slice.MODEL, Slice.VOLUMES}),
    ),
    Rule(
        check=_rules._check_ports,
        service_scope=ServiceScope.TARGET,
        requires=frozenset({Slice.MODEL, Slice.CONTAINERS, Slice.NETWORK}),
        force_waiver_code="port.waived",
    ),
    Rule(
        check=_rules._check_port_offsets,
        service_scope=ServiceScope.TARGET,
        requires=frozenset({Slice.MODEL}),
    ),
    Rule(
        check=_rules._check_memory,
        service_scope=ServiceScope.PREFLIGHT_ONLY,
        requires=frozenset({Slice.MODEL, Slice.RUNTIME, Slice.CONTAINERS}),
        force_waiver_code="memory.waived",
    ),
    Rule(
        check=_rules._check_host_resolution,
        modes=DOCTOR_ONLY,
        requires=frozenset({Slice.SETTINGS, Slice.CONTAINERS, Slice.NETWORK}),
    ),
    Rule(
        check=_rules._check_credentials,
        modes=DOCTOR_ONLY,
        requires=frozenset({Slice.CREDENTIALS, Slice.CONTAINERS, Slice.SETTINGS}),
    ),
)


def applicable_rules(req: PolicyRequest) -> tuple[Rule, ...]:
    return tuple(r for r in RULES if req.mode in r.modes)


def required_slices(
    req: PolicyRequest, *, extra: frozenset[Slice] | None = None
) -> frozenset[Slice]:
    """由选中规则元数据推导本次真正需要采集的观测分片并集。"""
    out: set[Slice] = set(extra or frozenset())
    for r in applicable_rules(req):
        out.update(r.requires)
    return frozenset(out)


def _make_view(obs: Observation, req: PolicyRequest, rule: Rule) -> RuleView:
    model = obs.model.value if obs.model.ok else ComposeModel(project="", services={})
    all_names = tuple(sorted(model.services))
    if rule.service_scope is ServiceScope.ALL:
        targets = all_names
    elif rule.service_scope is ServiceScope.TARGET:
        raw = all_names if req.mode is PolicyMode.DOCTOR else req.services
        targets = tuple(s for s in raw if s in model.services)
    else:
        raw = () if req.mode is PolicyMode.DOCTOR else req.services
        targets = tuple(s for s in raw if s in model.services)

    settings = (
        obs.settings.value
        if obs.settings.ok
        else SettingsSnapshot(values={}, secrets={}, sources={}, env_file_keys=frozenset())
    )
    runtime = (
        obs.runtime.value
        if obs.runtime.ok
        else RuntimeInfo(
            python_version="",
            python_ok=True,
            compose_version=None,
            compose_version_ok=False,
            docker_mem_total=None,
        )
    )
    return RuleView(
        spec=obs.spec,
        is_preflight=req.is_preflight,
        targets=targets,
        model=model,
        model_error=obs.model.error,
        settings=settings,
        containers=obs.containers.value if obs.containers.ok else (),
        runtime=runtime,
        network=obs.network,
        credential_checks=obs.credential_checks,
        files=obs.files,
        image_volumes=obs.image_volumes,
        image_volumes_error=obs.image_volumes_error,
    )


def _required_slices_ok(obs: Observation, rule: Rule) -> bool:
    available = {
        Slice.MODEL: obs.model.ok,
        Slice.SETTINGS: obs.settings.ok,
        Slice.CONTAINERS: obs.containers.ok,
        Slice.RUNTIME: obs.runtime.ok,
    }
    return all(available.get(sl, True) for sl in rule.requires)


def evaluate_policy(obs: Observation, req: PolicyRequest) -> list[Finding]:
    """聚合全部适用规则的 Finding（目标范围裁剪、--force 豁免与失败分片跳过统一在引擎层处理）。"""
    findings: list[Finding] = []
    for rule in applicable_rules(req):
        if rule.force_waiver_code and req.force:
            findings.append(make_finding(rule.force_waiver_code, Severity.INFO))
            continue
        if not _required_slices_ok(obs, rule):
            continue
        findings.extend(rule.check(_make_view(obs, req, rule)))
    return findings


def blocking_findings(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.blocking]
