"""端口联动：由 spec.services[*].port_offsets 自动派生未显式端口，或把显式冲突写回 .env。"""

from __future__ import annotations

from dataclasses import dataclass

from ..domain.dotenv import EnvDocument
from ..domain.models import ComposeModel
from ..domain.specs import Spec
from ..errors import DevError
from .context import AppContext


@dataclass(frozen=True)
class PortLinkFix:
    service: str
    var: str
    current: int
    expected: int
    label: str


def compute_port_fixes(model: ComposeModel, spec: Spec) -> tuple[PortLinkFix, ...]:
    """找出显式设置了目标端口但不满足偏移关系的端口（派生值已由 Compose env 自动生效）。"""
    out: list[PortLinkFix] = []
    for sspec in spec.services.values():
        svc = model.services.get(sspec.name)
        if svc is None:
            continue
        for off in sspec.port_offsets:
            bp = svc.port_for_container(off.base)
            tp = svc.port_for_container(off.target)
            if bp is None or tp is None:
                continue
            expected = bp.host_port + off.offset
            if tp.host_port != expected:
                tv = model.port_var_for(sspec.name, off.target)
                if tv is not None:
                    out.append(
                        PortLinkFix(
                            service=sspec.name,
                            var=tv.var,
                            current=tp.host_port,
                            expected=expected,
                            label=off.label,
                        )
                    )
    return tuple(out)


def apply_port_fixes(ctx: AppContext) -> tuple[PortLinkFix, ...]:
    if not ctx.env_store.dotenv_exists():
        raise DevError(
            "缺少 .env，无法写回端口修正；请先运行 ./dev init",
            code="dotenv_missing",
        )
    model = ctx.compose.model()
    fixes = compute_port_fixes(model, ctx.spec)
    if fixes:
        doc = EnvDocument.parse(ctx.env_store.read_text())
        for f in fixes:
            doc.set(f.var, str(f.expected))
        ctx.env_store.write_env_atomic(doc.render())
        ctx.compose.invalidate_cache()
    return tuple(fixes)
