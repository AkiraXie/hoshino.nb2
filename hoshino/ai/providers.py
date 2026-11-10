"""Pydantic AI model / agent 工厂。

根据 ``ProviderRecord`` + 显式 model 名构建对应协议格式的 model，并按
(provider_id, provider 快照, model, 代理) 缓存 ``Agent``。缓存 key 不含
system_prompt：persona 与工具都通过动态注入解析，不随 scope/绑定变化失效；
一个缓存 Agent 服务多 scope。
"""

from __future__ import annotations

from typing import Any

from loguru import logger
from nonebot_plugin_uninfo import get_session
from pydantic_ai import Agent, RunContext
from pydantic_ai.output import TextOutput, ToolOutput
from pydantic_ai.toolsets import (
    ApprovalRequiredToolset,
    DynamicToolset,
    FunctionToolset,
)

from . import persona, prompts, reply
from .deps import AgentDeps
from .instructions import RuntimeContextToolset
from .models import (
    build_auxiliary_model,
    build_model,
    build_model_settings,
    clear_model_resources,
    register_model_cache,
)
from .preamble import guard_reply
from .provider import ProviderRecord
from .tools import (
    approval_required,
    build_tool_search_capability,
    build_toolset_tools,
    disclosure_enabled,
    tool_instructions_parts,
)

_agent_cache: dict[tuple[Any, ...], Agent] = {}

# 兼容旧调用方：model 构建 API 仍从本模块 re-export。
__all__ = [
    "build_agent",
    "build_auxiliary_model",
    "build_model",
    "build_model_settings",
    "clear_agent_cache",
    "register_model_cache",
]

# persona 与 output.md 之间的过渡：文档自带 H1 标题，只留空行分隔，
# 不写「小习惯」之类的引导语——与文档里「硬约束，不是建议」的口吻保持一致。
OUTPUT_STYLE_HEADER = "\n\n"

# chat 的输出形态是二选一的：直接写文字（纯文本终局）或调 reply 工具交出
# 「形态 + 正文」（工具文档见 reply.deliver_reply）。Task 用 run 级 output_type
# 覆盖本 schema，不受影响。
CHAT_OUTPUT_TYPE = [
    TextOutput(guard_reply),
    ToolOutput(reply.deliver_reply, name=reply.TOOL_NAME),
]


async def _persona_system_prompt(ctx: RunContext[AgentDeps]) -> str:
    """每 run 解析 persona：Task 用冻结快照，chat 用三级解析。

    这里只放静态段（persona → 示例对话 → ``output.md``），保证同一 scope 的
    system prompt 前缀稳定、可命中 prompt cache。时间戳与当前模型名是逐请求变化的
    runtime context，由 ``RuntimeContextToolset`` 追加在所有 instructions 之后
    （见 ``instructions.py``），不再插在静态段中间。
    """
    task = getattr(ctx.deps, "task", None)
    if task is not None:
        base = getattr(task, "persona_prompt", None) or ctx.deps.config.system_prompt
        # Task 是结构化产出（research/plan），不注入示例对话与模板变量。
        dialogs_prompt = ""
    else:
        base = persona.resolve_prompt(ctx.deps.scope_key, ctx.deps.config)
        base = _render_persona_safe(
            base,
            await _persona_variables(ctx),
            scope_key=ctx.deps.scope_key,
        )
        dialogs_prompt = prompts.build_dialogs_prompt(persona.resolve_dialogs(ctx.deps.scope_key))
    style = f"{OUTPUT_STYLE_HEADER}{prompts.OUTPUT_STYLE_RULES}"
    if dialogs_prompt:
        return f"{base}\n\n{dialogs_prompt}{style}"
    return f"{base}{style}"


async def _persona_variables(ctx: RunContext[AgentDeps]) -> dict[str, str]:
    """构造 persona 模板变量：内置 + 尽力解析群名/发消息人昵称。"""
    variables = persona.builtin_variables(ctx.deps.scope_key)
    event = getattr(ctx.deps, "event", None)
    if event is None:
        return variables
    try:
        session = await get_session(bot=ctx.deps.bot, event=event)
        if session is not None:
            group = getattr(session, "group", None)
            if group is not None and getattr(group, "group_name", None):
                variables["group_name"] = str(group.group_name)
            member = getattr(session, "member", None)
            if member is not None and getattr(member, "user_name", None):
                variables["user_name"] = str(member.user_name)
    except Exception:
        logger.debug("AI 群名/昵称解析失败，保留空串，不阻塞主流程", exc_info=True)
    return variables


def _render_persona_safe(text: str, variables: dict[str, str], *, scope_key) -> str:
    """渲染 persona 模板；未知变量 fail loud 但回退原文并记日志。"""
    try:
        return persona.render_persona(text, variables)
    except ValueError as exc:
        logger.warning(f"AI persona 模板渲染失败 scope={scope_key} error={exc}")
        return text


def _resolve_toolset(ctx: RunContext[AgentDeps]) -> FunctionToolset | None:
    """每 run 按 deps 解析工具集；无工具时返回 None（DynamicToolset 接受 None）。

    ``timeout`` 是单步超时的一部分：单个工具执行超过它会被 pydantic-ai 转成模型
    可见的重试提示（不直接杀 run），避免删掉整轮墙钟后某个卡死的工具让本轮无限挂住。

    工具用 ``build_toolset_tools`` 包装：非常驻工具带 ``defer_loading=True``，
    由 ToolSearch capability 动态揭示；发现语义写进 ToolDefinition.metadata，
    不下发模型，只供 search_tools 检索。
    """
    disclosure = disclosure_enabled(ctx.deps.config)
    tools = build_toolset_tools(ctx.deps, disclosure=disclosure)
    if not tools:
        return None
    return FunctionToolset(
        tools,
        timeout=ctx.deps.config.step_timeout_seconds,
        instructions=tool_instructions_parts(ctx.deps),
    )


def build_agent(
    provider_id: str,
    provider: ProviderRecord,
    model: str,
    *,
    proxy: str | None = None,
    tool_max_retries: int = 3,
    step_timeout_seconds: float | None = None,
    tool_search_max_results: int = 8,
) -> Agent:
    """构建并缓存 Agent。缓存 key 含 provider 快照、model 名、代理、单步超时与搜索上限。

    ``tool_max_retries``：工具调用失败重试预算，默认 3（pydantic-ai 默认 1，
    web_fetch 类抓取工具偶发失败会触发 "exceeded max retries" 杀掉整轮 run）。
    ``step_timeout_seconds``：单次模型请求的超时；provider 行显式设置了
    ``timeout_seconds`` 时优先用行值，两者都没有则沿用 http client 默认超时。
    联网搜索不在此注入 capability：统一走 ``web_search`` 工具（dsh 同款独立
    原生搜索请求，见 ``tools/web/web_search.py``）。
    自定义 ``ToolSearch`` capability 恒定注入（中文语义检索）：只有 ``_resolve_toolset``
    按 scope 配置标了 ``defer_loading`` 的工具时才会产生 ``search_tools``；关闭披露
    （``AI_TOOL_DISCLOSURE=0``）时没有 deferred 工具，capability 零开销。
    ``tool_search_max_results``：单次搜索最多返回的工具数。
    """
    key = (
        provider_id,
        provider,
        model,
        proxy,
        tool_max_retries,
        step_timeout_seconds,
        tool_search_max_results,
    )
    agent = _agent_cache.get(key)
    if agent is None:
        model_obj = build_model(provider, model, proxy=proxy)
        model_settings = build_model_settings(provider, default_timeout=step_timeout_seconds)
        capabilities = [build_tool_search_capability(tool_search_max_results)]
        agent = Agent(
            model=model_obj,
            model_settings=model_settings,
            deps_type=AgentDeps,
            output_type=CHAT_OUTPUT_TYPE,
            retries={"tools": max(1, tool_max_retries), "output": 1},
            capabilities=capabilities,
            toolsets=[
                # 常驻挂载：approval_required 按 deps 判定，chat（task=None）从不审批。
                # ApprovalRequiredToolset 是 WrapperToolset，需包装 DynamicToolset。
                ApprovalRequiredToolset(
                    DynamicToolset(_resolve_toolset, per_run_step=False),
                    approval_required_func=approval_required,
                ),
                # 运行时上下文（时间/模型）放在所有工具说明之后，保护静态前缀缓存。
                RuntimeContextToolset(),
            ],
        )
        agent.system_prompt(dynamic=True)(_persona_system_prompt)
        _agent_cache[key] = agent
    return agent


def clear_agent_cache() -> None:
    """清空 Agent / model 缓存并关闭已创建的 http client（配置变更或测试时使用）。"""
    _agent_cache.clear()
    clear_model_resources()
