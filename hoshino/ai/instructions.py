"""运行时上下文指令：放在请求最后，避免动态内容破坏 prompt cache。

时间戳与当前模型名每次请求都可能变化（时间是逐请求求值，模型名随 provider 切换）。
它们原先拼在 system prompt 中间，后面还跟着 ``output.md`` 与工具说明，导致动态段
之后的静态内容在每轮都被迫重算缓存。这里把它们移到 toolset instructions 的末尾：
pydantic-ai 会把 toolset instructions 追加在 system prompt 与工具说明之后，且
``InstructionPart.sorted`` 对同为 dynamic 的片段保持相对顺序，因此静态前缀
（persona / 示例对话 / output.md / 工具策略 / 技能清单）可以稳定命中缓存。

不放进 ``Agent.system_prompt`` 的原因：system prompt 在请求里排在所有 instructions
之前，放在它末尾仍然会挡住后续工具说明的缓存。
"""

from __future__ import annotations

from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.messages import InstructionPart
from pydantic_ai.toolsets import AbstractToolset, ToolsetTool

from . import prompts
from .deps import AgentDeps


class RuntimeContextToolset(AbstractToolset[AgentDeps]):
    """只贡献 instructions、不提供工具；始终排在 toolset 列表最后。"""

    @property
    def id(self) -> str:
        return "runtime_context"

    async def get_tools(self, ctx: RunContext[AgentDeps]) -> dict[str, ToolsetTool[AgentDeps]]:
        return {}

    async def call_tool(
        self,
        name: str,
        tool_args: dict[str, Any],
        ctx: RunContext[AgentDeps],
        tool: ToolsetTool[AgentDeps],
    ) -> Any:
        raise LookupError(f"runtime context toolset 不执行工具：{name}")

    async def get_instructions(self, ctx: RunContext[AgentDeps]) -> list[InstructionPart]:
        telemetry = getattr(ctx.deps, "telemetry", None)
        parts = [
            prompts.build_time_prompt(),
            prompts.build_model_prompt(getattr(telemetry, "model", "")),
        ]
        return [InstructionPart(content=part, dynamic=True) for part in parts if part]
