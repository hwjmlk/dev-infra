"""目标展开、依赖闭包与反向依赖（纯函数）。"""

from __future__ import annotations

from .models import ComposeModel
from .values import CORE_GROUP


def groups_of(model: ComposeModel) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for name in sorted(model.services):
        svc = model.services[name]
        for group in svc.profiles or (CORE_GROUP,):
            groups.setdefault(group, []).append(name)
    return dict(sorted(groups.items()))


def default_targets(model: ComposeModel) -> list[str]:
    return sorted(name for name, svc in model.services.items() if not svc.profiles)


def expand_targets(model: ComposeModel, targets: list[str] | tuple[str, ...] | None) -> list[str]:
    """展开服务名或分组名；不带依赖闭包、不查互斥。未知目标抛 ValueError 由上层包装。"""
    refs = list(targets) if targets else default_targets(model)
    groups = groups_of(model)
    result: list[str] = []
    for target in refs:
        if target in model.services:
            names = [target]
        elif target in groups:
            names = groups[target]
        else:
            raise ValueError(
                f"未知目标 {target!r}；可用服务：{', '.join(sorted(model.services))}；"
                + f"分组：{', '.join(sorted(groups))}"
            )
        for name in names:
            if name not in result:
                result.append(name)
    return result


def dependency_closure(model: ComposeModel, selected: list[str]) -> list[str]:
    """前向依赖闭包（拓扑序）；depends_on 有环抛 ValueError。"""
    ordered: list[str] = []
    done: set[str] = set()
    path: list[str] = []

    def visit(name: str) -> None:
        if name in done:
            return
        if name in path:
            raise ValueError(f"depends_on 存在环：{' -> '.join(path + [name])}")
        path.append(name)
        for dep in model.services[name].depends:
            if dep in model.services:
                visit(dep)
        path.pop()
        done.add(name)
        ordered.append(name)

    for name in selected:
        visit(name)
    return ordered


def profiles_for(model: ComposeModel, selected: list[str]) -> list[str]:
    return sorted(
        {p for name in selected if name in model.services for p in model.services[name].profiles}
    )


def reverse_dependents(
    model: ComposeModel, selected: list[str] | tuple[str, ...], running: list[str] | tuple[str, ...]
) -> list[str]:
    """在运行中的服务里，有哪些（经传递依赖）依赖本次将被拆除/停止的服务。"""
    chosen = set(selected)
    result: list[str] = []
    for name in running:
        if name in chosen or name not in model.services:
            continue
        if set(dependency_closure(model, [name])) & chosen:
            result.append(name)
    return sorted(result)
