"""doctor 用例：环境/配置/密钥/端口/内存/一致性全量体检（默认只读，--fix-ports 显式修复端口联动）。"""

from __future__ import annotations

from dataclasses import dataclass

from ..domain.models import Finding
from ..domain.policy import PolicyMode, PolicyRequest, evaluate_policy
from ..domain.values import Severity
from .context import AppContext
from .observation import collect_observation
from .port_links import PortLinkFix, apply_port_fixes


@dataclass(frozen=True)
class DoctorOutcome:
    findings: list[Finding]
    fixed_ports: tuple[PortLinkFix, ...] = ()

    @property
    def summary(self) -> dict[str, int]:
        counts = {s: sum(1 for f in self.findings if f.severity is s) for s in Severity}
        return {
            "pass": counts[Severity.PASS],
            "warn": counts[Severity.WARN],
            "fail": counts[Severity.FAIL],
            "info": counts[Severity.INFO],
            "total": len(self.findings),
        }

    @property
    def has_fail(self) -> bool:
        return any(f.blocking for f in self.findings)

    def to_data(self) -> dict[str, object]:
        return {
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
            "fixed_ports": list(self.fixed_ports),
        }


def run_doctor_outcome(ctx: AppContext, *, fix_ports: bool = False) -> DoctorOutcome:
    fixed: tuple[PortLinkFix, ...] = ()
    req = PolicyRequest(mode=PolicyMode.DOCTOR)
    if fix_ports:
        # 写回端口与后续体检快照在同一排他锁内完成，避免锁外并发改动造成结果不一致
        with ctx.lock.lock("doctor --fix-ports"):
            fixed = apply_port_fixes(ctx)
            obs = collect_observation(ctx, req)
    else:
        # 只读体检使用共享锁，保证观测期间不被变更命令穿插造成撕裂快照
        with ctx.lock.lock("doctor", shared=True):
            obs = collect_observation(ctx, req)
    return DoctorOutcome(findings=evaluate_policy(obs, req), fixed_ports=fixed)
