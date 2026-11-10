"""bot/service_manage：管理本群 aichat 服务启停。需 live event + ADMIN。"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field
from pydantic_ai import RunContext

from hoshino.core.service import Service

from ...deps import AgentDeps

ServiceAction = Literal["status", "enable", "disable"]


async def service_manage(
    ctx: RunContext[AgentDeps],
    action: Annotated[
        ServiceAction, Field(description="操作：status 查看 / enable 启用 / disable 停用")
    ] = "status",
) -> str:
    """管理本群 AI 服务启停。

    - status：查看本群 aichat 服务是否启用
    - enable：启用本群服务（需群管理员）
    - disable：停用本群服务（需群管理员）

    仅作用于当前会话所在群/会话。
    """
    sv = Service.get_loaded_services().get("aichat")
    if sv is None:
        return "aichat 服务未加载。"
    scope_key = ctx.deps.scope_key
    if not scope_key:
        return "无法解析当前 scope。"

    if action == "status":
        enabled = sv.check_enabled(scope_key)
        return f"本群 AI 服务{'已启用' if enabled else '未启用'}。"

    if action in ("enable", "disable"):
        if not (ctx.deps.permissions.is_admin or ctx.deps.permissions.is_superuser):
            return f"{action} 需要群管理员权限。"
        if action == "enable":
            sv.set_enable(scope_key)
        else:
            sv.set_disable(scope_key)
        return f"本群 AI 服务已{'启用' if action == 'enable' else '停用'}。"

    return "未知操作。"
