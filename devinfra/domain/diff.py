"""三维状态漂移对比（纯函数，零 IO）：配置、镜像、运行健康。

三个独立维度互不污染：
- config_state: in_sync / out_of_sync / unknown / absent（由 config-hash 与端口决定）
- image_state:  in_sync / out_of_sync / unknown / not_checked / absent（由 Image ID 决定）
- health_state: healthy / unhealthy / starting / none / stopped / absent
主 state 取最严：
1. 容器不存在 -> absent
2. 任一已知维度漂移（配置不一致、镜像 ID 不一致、容器 unhealthy） -> out_of_sync
3. 无已知漂移但配置或镜像维度无法确定 -> unknown
4. 其余 -> in_sync
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from .models import ComposeModel, ContainerInfo


@dataclass(frozen=True)
class ServiceDrift:
    service: str
    state: str  # "in_sync" | "out_of_sync" | "absent" | "unknown"
    reasons: tuple[str, ...] = field(default=())
    desired_ports: tuple[str, ...] = field(default=())
    actual_ports: tuple[str, ...] = field(default=())
    config_state: str = "unknown"
    image_state: str = "not_checked"
    health_state: str = "none"
    image: str = ""
    expected_image_id: str = ""
    actual_image_id: str = ""


def _health_state(container: ContainerInfo) -> str:
    if not container.running:
        return "stopped"
    h = container.health
    return h if h in ("healthy", "unhealthy", "starting") else "none"


def compute_diff(
    model: ComposeModel,
    desired_hashes: Mapping[str, str],
    containers: list[ContainerInfo] | tuple[ContainerInfo, ...],
    *,
    expected_image_ids: Mapping[str, str] | None = None,
    hashes_error: str = "",
) -> list[ServiceDrift]:
    by_service: dict[str, list[ContainerInfo]] = {}
    for c in containers:
        by_service.setdefault(c.service, []).append(c)

    out: list[ServiceDrift] = []
    for name in sorted(model.services):
        svc = model.services[name]
        desired_ports = tuple(sorted(f"{p.host_port}->{p.container_port}" for p in svc.ports))
        candidates = by_service.get(name, [])
        container = next(
            (c for c in candidates if c.running), candidates[0] if candidates else None
        )
        if container is None:
            out.append(
                ServiceDrift(
                    service=name,
                    state="absent",
                    reasons=("not_created",),
                    desired_ports=desired_ports,
                    config_state="absent",
                    image_state="absent",
                    health_state="absent",
                    image=svc.image,
                )
            )
            continue

        actual_ports = tuple(sorted(f"{hp}->{cp}" for cp, hp in container.ports.items()))
        ports_same = actual_ports == desired_ports
        reasons: list[str] = []
        definite_drift = False

        # 1. 配置维度（仅由 hash 与端口决定）
        want_hash = desired_hashes.get(name, "")
        got_hash = container.config_hash
        hash_differs = bool(want_hash and got_hash and want_hash != got_hash)
        if hash_differs:
            reasons.append("config_hash_changed")
        if not ports_same:
            reasons.append("ports_changed")

        if not ports_same:
            # 端口映射已确定不一致时，即使 hash 不可用也属确定的配置漂移
            config_state = "out_of_sync"
        elif want_hash and got_hash:
            config_state = "out_of_sync" if hash_differs else "in_sync"
        else:
            config_state = "unknown"
            reasons.append("desired_hash_error" if hashes_error else "hash_unavailable")
        if config_state == "out_of_sync":
            definite_drift = True

        # 2. 镜像维度（本地 tag 当前 Image ID vs 容器实际运行 Image ID）
        exp_img = (
            (expected_image_ids or {}).get(svc.image, "") if expected_image_ids is not None else ""
        )
        act_img = container.image_id
        image_state = "not_checked"
        if expected_image_ids is not None:
            if exp_img and act_img:
                image_state = "in_sync" if exp_img == act_img else "out_of_sync"
                if image_state == "out_of_sync":
                    reasons.append("image_id_changed")
                    definite_drift = True
            else:
                image_state = "unknown"
                reasons.append("image_id_unavailable")

        # 3. 健康维度
        health_state = _health_state(container)
        if health_state == "unhealthy":
            reasons.append("container_unhealthy")
            definite_drift = True

        if definite_drift:
            state = "out_of_sync"
        elif config_state == "unknown" or image_state == "unknown":
            state = "unknown"
        else:
            state = "in_sync"

        out.append(
            ServiceDrift(
                service=name,
                state=state,
                reasons=tuple(dict.fromkeys(reasons)),
                desired_ports=desired_ports,
                actual_ports=actual_ports,
                config_state=config_state,
                image_state=image_state,
                health_state=health_state,
                image=svc.image,
                expected_image_id=exp_img,
                actual_image_id=act_img,
            )
        )
    return out
