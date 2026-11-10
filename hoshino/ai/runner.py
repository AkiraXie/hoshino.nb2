"""通用 Agent runner：在当前任务内完整驱动一次 ``agent.iter()`` run 并返回结果。

pydantic-ai 的一次 run 是循环图（UserPromptNode → ModelRequestNode → CallToolsNode →
… → End(FinalResult)）。本模块在 ``async with agent.iter(...)`` 内把图跑到结束，
再返回最终结果；异常（含工具失败）照常抛出，由调用方统一记录遥测。

注意：``agent.iter`` 上下文内部由 pydantic_graph 管理 anyio task group / cancel scope，
enter 与 exit 必须发生在同一个任务。因此不要把 run 循环以异步生成器形式暴露给调用方：
调用方提前 break/return 会把迭代器悬空在 ``async with`` 内，scope 退出被推迟到
asyncgen GC finalizer，泄漏在 matcher 任务的 scope 栈上，导致 NoneBot 的 shield
CancelScope 退出时报 "Attempted to exit a cancel scope that isn't the current
tasks's current cancel scope"。

per_run_step=False 的 DynamicToolset 在 for_run 时只求值一次工具集，scope 的工具类别在
单次对话中不变，这正确且省 DB 查询。
"""

from __future__ import annotations

import asyncio
import hashlib
import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from httpx import TransportError
from loguru import logger
from pydantic_ai import Agent
from pydantic_ai.exceptions import (
    ModelHTTPError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
    UserError,
)
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    RetryPromptPart,
    ToolReturnPart,
    UserContent,
    UserPromptPart,
)
from pydantic_ai.run import AgentRunResult
from pydantic_ai.tools import DeferredToolResults
from pydantic_ai.usage import UsageLimits
from pydantic_graph import End, GraphRunContext

from . import compaction, hooks
from .deps import AgentDeps
from .paths import tool_overflow_dir


@dataclass(frozen=True, slots=True)
class RunEvent:
    """run 迭代期间的一个图节点事件。"""

    node: Any  # UserPromptNode / ModelRequestNode / CallToolsNode / …
    ctx: GraphRunContext


@dataclass(slots=True)
class StepDetail:
    """单步 model request 的上下文度量快照（debug 观测用）。

    上下文度量与 ``delta`` 在请求发出前快照；``duration``/``elapsed`` 在下一
    节点事件到达时结算——图节点事件在开始执行前触发，事件间隔属于刚执行完的
    节点（与 zssm ``_RunChain`` 同一归因规则）。请求未完成（中途失败/超时）
    时耗时字段保持 0。
    """

    step: int = 0
    msgs: int = 0  # message_history 消息数
    parts: int = 0  # 所有消息的 parts 总数
    text_chars: int = 0  # 文本+思考内容总字符数（含 ThinkingPart 的 raw_content）
    response_chars: int = 0  # 上一步模型响应的文本+思考字符数
    delta: float = 0.0  # 上一步完成 → 本步发出的间隔（主要是中间的工具执行）
    duration: float = 0.0  # 本次 model request 自身耗时（发出 → 响应完整返回）
    elapsed: float = 0.0  # 该步完成时刻距 run 开始的墙钟秒


@dataclass(slots=True)
class ToolAudit:
    """一次工具调用的审计记录（进程内，由 surfaces 落库）。

    token 字段是「发起这次调用的模型请求」用量按同一步工具调用数均摊后的份额，
    避免同一请求的 token 在多条工具记录里重复计数。缓存字段来自 provider 上报的
    ``cache_read_tokens`` / ``cache_write_tokens``，未上报时为 0。
    """

    step: int = 0
    name: str = ""
    call_id: str = ""
    args_summary: str = "{}"
    started_at: float = 0.0
    duration_ms: float = 0.0
    result_chars: int = 0
    status: str = "pending"  # pending | ok | error | aborted
    request_tokens: int = 0
    response_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(slots=True)
class RunLog:
    """一次 turn 的进程内观测收集（可观测/审计，非持久化对象）。

    ``run_agent`` 在迭代图节点时填充 steps / step_at / tool_calls / tool_audits；
    started_at 在首次进入时设置（跨 retry 尝试不重置），ended_at / reason 在
    退出或异常时设置。``reason`` 取值：completed | error | timeout |
    max-requests | aborted。step_at / step_details 耗时在下一步事件到达时结算
    （节点事件先于执行触发，间隔归因给刚完成的节点）；请求未完成（失败/超时）
    则不结算。
    """

    started_at: float = 0.0
    ended_at: float = 0.0
    steps: int = 0
    step_at: list[float] = field(default_factory=list)  # 每个 model request 完成时刻
    step_details: list[StepDetail] = field(default_factory=list)  # 每步上下文度量
    tool_calls: list[dict] = field(default_factory=list)  # {name, args_summary}
    tool_audits: list[ToolAudit] = field(default_factory=list)  # 每次工具调用审计
    reason: str = ""


def summarize_content(content: Any, limit: int = 200) -> str:
    """把消息部件内容压缩成日志摘要：文本截断、二进制标类型/大小、列表逐项。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content if len(content) <= limit else content[:limit] + "…"
    if isinstance(content, bytes):
        return f"<bytes:{len(content)}>"
    if isinstance(content, list):
        joined = " | ".join(summarize_content(item, limit) for item in content)
        return joined if len(joined) <= limit else joined[:limit] + "…"
    data = getattr(content, "data", None)
    media_type = getattr(content, "media_type", None)
    if isinstance(data, bytes):
        return f"<{media_type or 'binary'}:{len(data)}B>"
    text = str(content)
    return text if len(text) <= limit else text[:limit] + "…"


def _last_message_summary(state: Any) -> str:
    """从 AgentState.message_history 尾部提取上一步产生的消息摘要。

    duck-typed 容忍版本差异；提取 UserPromptPart（首轮提问）/ ToolReturnPart
    （工具结果）/ RetryPromptPart（重试），其余部件跳过。
    """
    history = getattr(state, "message_history", None) or []
    if not history:
        return ""
    pieces: list[str] = []
    for part in getattr(history[-1], "parts", None) or []:
        name = type(part).__name__
        match name:
            case "UserPromptPart":
                pieces.append(f"user: {summarize_content(getattr(part, 'content', None), 120)}")
            case "ToolReturnPart":
                tool = getattr(part, "tool_name", "")
                pieces.append(
                    f"tool {tool} → {summarize_content(getattr(part, 'content', None), 160)}"
                )
            case "RetryPromptPart":
                pieces.append(f"retry: {summarize_content(getattr(part, 'content', None), 120)}")
    return " ｜ ".join(pieces)


def redact_args(args: Any) -> str:
    """把工具参数脱敏为「键名 + 值长度」摘要，不落完整参数（供 tool/call 事件）。

    与 ``task/scheduler._params_summary`` 同语义；此处单独实现以规避
    scheduler → runtime → runner 的循环 import（未来可抽公共 util 合并）。
    """
    if args is None:
        return "{}"
    if isinstance(args, str):
        return f"<str:{len(args)}>"
    if isinstance(args, dict):
        parts = []
        for key, value in args.items():
            if isinstance(value, str | bytes):
                parts.append(f"{key}=<{len(value)}>")
            else:
                parts.append(f"{key}={type(value).__name__}")
        return "{" + ", ".join(parts) + "}"
    return type(args).__name__


def summarize_args(args: Any, limit: int = 50) -> str:
    """提取工具调用主负载摘要（URL / 查询词 / 路径等），超限截断加 …。

    与 ``redact_args`` 的「键名 + 长度」脱敏互补：实时日志需要看到模型
    到底在抓哪个网站、搜什么词、读哪个文件，因此取字符串参数原值展示，
    超长截断，换行折叠为单行。
    """
    if args is None:
        return ""
    if isinstance(args, str):
        text = args
    elif isinstance(args, dict):
        pieces = []
        for key, value in args.items():
            if isinstance(value, str) and value:
                pieces.append(f"{key}={value}")
            elif isinstance(value, bytes):
                pieces.append(f"{key}=<bytes:{len(value)}>")
            elif value is not None:
                pieces.append(f"{key}={type(value).__name__}")
        text = ", ".join(pieces)
    else:
        text = str(args)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _part_chars(part: Any) -> int:
    """一个消息部件的文本字符数（duck-typed）。

    ``content`` 覆盖 TextPart / UserPromptPart / ToolCallPart（str 或 TextContent 列表）；
    ThinkingPart 另有一份原始 CoT 在 ``provider_details['raw_content']``（Responses
    形态：summary 为空、正文走 reasoning_text），必须一并计入，否则思考规模恒为 0。
    """
    total = 0
    content = getattr(part, "content", None)
    if isinstance(content, str):
        total += len(content)
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, str):
                total += len(item)
            elif hasattr(item, "text") and isinstance(item.text, str):
                total += len(item.text)
    details = getattr(part, "provider_details", None)
    raw = details.get("raw_content") if isinstance(details, dict) else None
    if isinstance(raw, list):
        total += sum(len(chunk) for chunk in raw if isinstance(chunk, str))
    return total


def _measure_history(state: Any) -> tuple[int, int, int]:
    """度量 message_history 规模：(消息数, parts 总数, 文本+思考字符数)。"""
    history = getattr(state, "message_history", None) or []
    msgs = len(history)
    parts = 0
    text_chars = 0
    for msg in history:
        msg_parts = getattr(msg, "parts", None) or []
        parts += len(msg_parts)
        text_chars += sum(_part_chars(part) for part in msg_parts)
    return msgs, parts, text_chars


def _measure_response_chars(node: Any) -> int:
    """度量 CallToolsNode 上一步模型响应的文本 + 思考字符数（duck-typed）。"""
    response = getattr(node, "model_response", None)
    if response is None:
        return 0
    # 工具返回在下一步的 message_history 里以 ToolReturnPart 形式出现，
    # 但 CallToolsNode 自身携带 model_response（模型决定调哪些工具）。
    # 这里度量的是模型响应中的文本/思考部分大小。
    return sum(_part_chars(part) for part in getattr(response, "parts", None) or [])


def _tool_call_entries(node: Any) -> list[dict[str, Any]]:
    """duck-typed 提取 CallToolsNode 的工具调用（name / args / call_id）。

    容忍 pydantic-ai 版本差异；非 ``CallToolsNode`` 或解析失败返回空列表。
    ``call_id`` 用于下一步把 ToolReturnPart / RetryPromptPart 与调用配对。
    """
    if type(node).__name__ != "CallToolsNode":
        return []
    response = getattr(node, "model_response", None)
    entries: list[dict[str, Any]] = []
    for part in getattr(response, "parts", None) or []:
        name = getattr(part, "tool_name", None)
        if not name:
            continue
        entries.append(
            {
                "name": str(name),
                "args": getattr(part, "args", None),
                "call_id": str(getattr(part, "tool_call_id", "") or ""),
            }
        )
    return entries


def _tool_call_parts(node: Any) -> list[tuple[str, Any]]:
    """duck-typed 提取 CallToolsNode 的 (tool_name, args) 序列。"""
    return [(entry["name"], entry["args"]) for entry in _tool_call_entries(node)]


def _is_output_tool(ctx: GraphRunContext, name: str) -> bool:
    """输出工具（reply 等）不是「工具使用」，不进入工具审计。"""
    manager = getattr(getattr(ctx, "deps", None), "tool_manager", None)
    get_tool_def = getattr(manager, "get_tool_def", None)
    if not callable(get_tool_def):
        return False
    try:
        tool_def = get_tool_def(name)
    except Exception:
        return False
    return getattr(tool_def, "kind", None) == "output"


def _usage_values(usage: Any) -> tuple[int, int, int, int]:
    """从 RunUsage 读取 (输入, 输出, 缓存读, 缓存写) token；缺失字段记 0。"""
    return (
        int(getattr(usage, "input_tokens", 0) or 0),
        int(getattr(usage, "output_tokens", 0) or 0),
        int(getattr(usage, "cache_read_tokens", 0) or 0),
        int(getattr(usage, "cache_write_tokens", 0) or 0),
    )


def _share_usage(delta: tuple[int, int, int, int], count: int) -> list[tuple[int, int, int, int]]:
    """把一步模型请求的用量均摊到该步的多个工具调用（余数给前几个）。"""
    if count <= 0:
        return []
    quotient = [value // count for value in delta]
    remainder = [value % count for value in delta]
    return [
        tuple(quotient[field] + (1 if index < remainder[field] else 0) for field in range(4))
        for index in range(count)
    ]


def _content_chars(content: Any) -> int:
    """工具返回内容的规模（字符 / 字节 / 列表逐项 / 其余取 str 长度）。"""
    if content is None:
        return 0
    if isinstance(content, str | bytes):
        return len(content)
    if isinstance(content, list | tuple):
        return sum(_content_chars(item) for item in content)
    data = getattr(content, "data", None)
    if isinstance(data, bytes):
        return len(data)
    return len(str(content))


def _finalize_tool_results(message: Any, pending: dict[str, ToolAudit], now: float) -> None:
    """用下一次 ModelRequest 的 tool return / retry 结算 pending 审计。

    注意 pydantic-ai 的 tool-return 请求在 ``ModelRequestNode.run()`` 里才 append 到
    history；节点事件先于执行触发，所以要从节点的 ``request`` 取 parts，而不是
    ``state.message_history[-1]``（那里还是上一步的 ModelResponse）。
    """
    for part in getattr(message, "parts", None) or []:
        call_id = str(getattr(part, "tool_call_id", "") or "")
        audit = pending.pop(call_id, None) if call_id else None
        if audit is None:
            continue
        if isinstance(part, RetryPromptPart):
            audit.status = "error"
        elif isinstance(part, ToolReturnPart):
            audit.status = "ok"
        else:
            pending[call_id] = audit
            continue
        audit.result_chars = _content_chars(getattr(part, "content", None))
        audit.duration_ms = max(0.0, (now - audit.started_at) * 1000)


def _finalize_pending_audits(run_log: RunLog) -> None:
    """run 结束时仍无返回的调用（审批挂起 / 异常中断）标记 aborted。"""
    now = time.time()
    for audit in run_log.tool_audits:
        if audit.status != "pending":
            continue
        audit.status = "aborted"
        audit.duration_ms = max(0.0, (now - audit.started_at) * 1000)


def tool_calls_from_node(node: Any) -> list[str]:
    """从图节点提取本步发起的工具调用名（duck-typed，容忍 pydantic-ai 版本差异）。

    供失败日志标注“失败前调用过哪些工具”（如 web_search），帮助定位是模型
    侧问题还是工具侧问题。非 ``CallToolsNode`` 或解析失败一律返回空列表。
    """
    return [name for name, _ in _tool_call_parts(node)]


def tool_call_events_from_node(node: Any) -> list[dict]:
    """从图节点提取本步发起的工具调用事件（name + 脱敏参数摘要）。

    参数走 ``redact_args`` 脱敏，供 ``RunLog.tool_calls`` 落 ``tool/call``
    持久化事件。非 ``CallToolsNode`` 或解析失败返回空列表。
    """
    return [
        {"name": name, "args_summary": redact_args(args)} for name, args in _tool_call_parts(node)
    ]


def tool_call_briefs_from_node(node: Any) -> list[tuple[str, str]]:
    """工具调用的主负载摘要（URL / 查询词 / 路径，50 字截断），供实时日志。"""
    return [(name, summarize_args(args)) for name, args in _tool_call_parts(node)]


def describe_node(node: Any, ctx: GraphRunContext) -> str | None:
    """把单个图节点转成实时日志描述；无内容的节点返回 None。

    供 chat / zssm 的实时日志回调使用（info 级别，每步即时打印，不再攒到最后）：
    - ModelRequestNode → 上一步动作摘要（用户提问 / 工具结果 / 重试）；
    - CallToolsNode → 本步发起的工具调用清单（主负载摘要，50 字截断：
      web_fetch 抓哪个网站、web_search 搜什么词、file_view 读哪个文件）。
    """
    name = type(node).__name__
    if name == "ModelRequestNode":
        state = getattr(ctx, "state", None)
        detail = _last_message_summary(state)
        return f"model_request · {detail}" if detail else "model_request"
    if name == "CallToolsNode":
        calls = tool_call_briefs_from_node(node)
        if not calls:
            return None
        joined = " | ".join(f"{name}({brief})" if brief else name for name, brief in calls)
        return f"tools · {joined}"
    return None


def result_new_messages(result: Any, history: Sequence[ModelMessage]) -> list[ModelMessage]:
    """Return messages emitted by a run, with legacy test-double compatibility."""
    new_messages = getattr(result, "new_messages", None)
    if callable(new_messages):
        return list(new_messages())
    return list(result.all_messages())[len(history) :]


_WRAPUP_INSTRUCTION = (
    "你已达到本轮工具调用次数的上限。请停止调用任何工具，"
    "基于已经收集到的信息直接总结回答用户的问题；信息不足的部分如实说明。"
)


def retry_backoff_seconds(attempt: int, *, base: float = 0.5, cap: float = 4.0) -> float:
    """重试等待：指数退避 + 抖动（attempt 从 1 开始）。"""
    delay = min(base * (2 ** (attempt - 1)), cap)
    return delay + random.uniform(0, delay * 0.5)


async def _write_spill_file(spill_dir: Path, content: str) -> str | None:
    """把工具超限内容写入溢出目录（内容 hash 幂等，跨 run 复用）。"""
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    path = spill_dir / f"tool_{digest}.txt"
    if not path.exists():
        try:

            def _do() -> None:
                spill_dir.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")

            await asyncio.to_thread(_do)
        except OSError as exc:
            logger.warning("AI tool result spill write failed: {}", exc)
            return None
    return str(path)


async def _spill_oversized_tool_results(history: list[Any], config: Any) -> bool:
    """run 内把超限工具返回溢出落盘，替换为预览 + 路径提示（幂等，只执行一次）。

    只改本次 run 的临时历史；持久化事件日志仍保留完整工具返回。
    """
    max_chars = getattr(config, "tool_result_spill_max_chars", 0) or 0
    if max_chars <= 0:
        return False
    spill_dir = tool_overflow_dir(config)
    changed = False
    for message in history:
        for part in getattr(message, "parts", None) or []:
            if type(part).__name__ != "ToolReturnPart":
                continue
            content = getattr(part, "content", None)
            if not isinstance(content, str) or len(content) <= max_chars:
                continue
            path = await _write_spill_file(spill_dir, content)
            if path is None:
                continue
            # 激进策略：>1K 必落盘，对话只留短预览 + 路径，不占用上下文 token。
            preview = content[:400]
            part.content = (
                f"[工具输出过大：完整内容已保存到 {path}，"
                f"如需细节请用 file_view 读取该文件。]\n{preview}"
            )
            changed = True
    return changed


async def run_agent(
    agent: Agent[AgentDeps, Any],
    prompt: UserContent | None,
    *,
    deps: AgentDeps,
    message_history: Sequence[ModelMessage] | None = None,
    deferred_tool_results: DeferredToolResults | None = None,
    conversation_id: str | None = None,
    output_type=None,
    capabilities: Sequence[Any] | None = None,
    on_event: Callable[[RunEvent], None] | None = None,
    usage_limits: UsageLimits | None = None,
    run_log: RunLog | None = None,
) -> AgentRunResult | None:
    """驱动 Agent run 直到结束，返回最终结果（未正常结束时为 None）。

    ``prompt``：文本或带图（vision）UserContent 序列（chat 含图时传 ``[TextContent, ImageUrl/...]``）。
    ``on_event``：可选同步回调，每个图节点触发一次，供 heartbeat / 取消检查。
    ``deferred_tool_results``/``conversation_id`` 供 Task 审批恢复使用：审批决议后以
    原消息历史 + ``DeferredToolResults`` 重新进入 Agent，沿用同一 conversation 关联。
    ``output_type`` 供 Task 结构化输出（TaskOutput）；chat 不传（默认 str）。
    ``capabilities`` 供 Task 注入 harness 的 Planning/StepPersistence（chat 不传，
    与 agent 构造时的 capabilities 合并）。
    ``usage_limits``：run 级护栏（请求次数/token 上限，超限抛 UsageLimitExceeded）；
    持久化不能替代超时。
    ``run_log``：可选进程内观测收集器；填充 started_at/steps/tool_calls/ended_at/
    reason。chat 用它落 log-only 事件与失败日志的 tools 字段；task 不传。
    """
    if run_log is not None and run_log.started_at == 0.0:
        run_log.started_at = time.time()

    # debug 观测：上一步 CallToolsNode 的工具返回大小，供下一步 ModelRequestNode 关联。
    _last_response_chars = 0
    _last_request_start = 0.0
    # 工具审计：累计用量快照 + 等待 tool return 结算的调用（按 call_id 配对）。
    _last_usage = (0, 0, 0, 0)
    _pending_audits: dict[str, ToolAudit] = {}
    compacted = False
    spill_done = False
    wrap_injected = False

    async def _observe(node: Any, ctx: GraphRunContext) -> None:
        nonlocal _last_response_chars, _last_request_start, _last_usage
        nonlocal compacted, spill_done, wrap_injected
        config = getattr(deps, "config", None)
        state = getattr(ctx, "state", None)
        history = getattr(state, "message_history", None)
        if type(node).__name__ == "ModelRequestNode" and history:
            # 1. 超大工具返回溢出落盘（幂等）。
            if not spill_done:
                spill_done = await _spill_oversized_tool_results(history, config)
            # 2. 上下文软压缩（远程接口预留，当前本地摘要兜底）。
            if not compacted and getattr(config, "compaction_window_tokens", 0) > 0:
                compacted_history = await compaction.compact_history(
                    deps,
                    list(history),
                    model=getattr(agent, "model", None),
                    request_context=getattr(node, "last_request_context", None),
                )
                if compacted_history is not None:
                    history[:] = compacted_history
                    compacted = True
        if run_log is not None:
            now = time.time()
            name = type(node).__name__
            if name == "ModelRequestNode":
                run_log.steps += 1
                _last_request_start = now
                # 度量当前 message_history 规模（debug 日志）。
                msgs, parts, text_chars = _measure_history(state)
                prev_done = run_log.step_at[-1] if run_log.step_at else run_log.started_at
                run_log.step_details.append(
                    StepDetail(
                        step=run_log.steps,
                        msgs=msgs,
                        parts=parts,
                        text_chars=text_chars,
                        response_chars=_last_response_chars,
                        delta=now - prev_done,
                    )
                )
                # 上一步工具调用在进入本请求前已执行完：用本次 request 的 tool return
                # 结算审计（request 尚未 append 到 history）。
                request = getattr(node, "request", None)
                if request is not None:
                    _finalize_tool_results(request, _pending_audits, now)
                logger.debug(
                    f"AI step {run_log.steps} model_request start | "
                    f"msgs={msgs} parts={parts} text_chars={text_chars:,} "
                    f"resp_chars={_last_response_chars:,} "
                    f"gap={now - prev_done:.1f}s"
                )
                # 3. 步数上限强制收尾：剩余约 2 次请求时注入总结指令。
                request_limit = getattr(usage_limits, "request_limit", None)
                if (
                    request_limit
                    and run_log.steps >= max(2, int(request_limit) - 2)
                    and not wrap_injected
                ):
                    history.append(
                        ModelRequest(parts=[UserPromptPart(content=_WRAPUP_INSTRUCTION)])
                    )
                    wrap_injected = True
                    logger.info(f"AI step {run_log.steps} 接近请求上限，注入收尾指令")
            elif name == "CallToolsNode":
                calls = tool_call_events_from_node(node)
                run_log.tool_calls.extend(calls)
                # 工具审计：本次模型请求的用量增量按调用数均摊，记录到每个调用。
                # 输出工具（reply）不记：它结束本轮，没有可审计的“工具执行”。
                entries = [
                    entry
                    for entry in _tool_call_entries(node)
                    if not _is_output_tool(ctx, entry["name"])
                ]
                if entries:
                    usage_now = _usage_values(getattr(state, "usage", None))
                    delta = tuple(
                        max(0, current - previous)
                        for current, previous in zip(usage_now, _last_usage, strict=True)
                    )
                    _last_usage = usage_now
                    for entry, share in zip(
                        entries, _share_usage(delta, len(entries)), strict=True
                    ):
                        audit = ToolAudit(
                            step=run_log.steps,
                            name=entry["name"],
                            call_id=entry["call_id"],
                            args_summary=redact_args(entry["args"]),
                            started_at=now,
                            request_tokens=share[0],
                            response_tokens=share[1],
                            cache_read_tokens=share[2],
                            cache_write_tokens=share[3],
                        )
                        run_log.tool_audits.append(audit)
                        if audit.call_id:
                            _pending_audits[audit.call_id] = audit
                # 度量模型响应中的文本 + 思考大小（下一步 prompt 规模的参考）。
                _last_response_chars = _measure_response_chars(node)
                # 上一个 model request 恰在本事件前执行完毕：在此结算其耗时。
                # 事件在节点开始前触发，间隔归因给刚完成的节点（同 zssm _RunChain）。
                if run_log.step_details:
                    detail = run_log.step_details[-1]
                    detail.duration = now - _last_request_start
                    detail.elapsed = now - run_log.started_at
                    run_log.step_at.append(now)
                    logger.debug(
                        f"AI step {run_log.steps} model_request done | "
                        f"duration={detail.duration:.1f}s elapsed={detail.elapsed:.1f}s"
                    )
                joined = " ｜ ".join(f"{c['name']}{c['args_summary']}" for c in calls)
                logger.debug(
                    f"AI step {run_log.steps} tools | "
                    f"calls={joined} resp_chars={_last_response_chars:,}"
                )
        if on_event is not None:
            on_event(RunEvent(node=node, ctx=ctx))

    try:
        async with agent.iter(
            prompt,
            message_history=message_history,
            deps=deps,
            deferred_tool_results=deferred_tool_results,
            conversation_id=conversation_id,
            output_type=output_type,
            capabilities=capabilities,
            usage_limits=usage_limits,
        ) as agent_run:
            if not getattr(getattr(deps, "config", None), "stream_requests", False):
                async for node in agent_run:
                    await _observe(node, agent_run.ctx)
            else:

                async def _stream_and_advance(current_node: Any) -> Any:
                    async with current_node.stream(agent_run.ctx) as stream:
                        async for _ in stream:
                            pass
                    # pydantic-ai exposes no public "stream then advance" hook. Keep this
                    # version-bound call local so existing node callbacks still observe the run.
                    return await agent_run._advance_graph(current_node)  # noqa: SLF001

                node = agent_run.next_node
                while not isinstance(node, End):
                    await _observe(node, agent_run.ctx)
                    if type(node).__name__ != "ModelRequestNode":
                        node = await agent_run.next(node)
                        continue
                    try:
                        # pydantic-ai's public ``next`` always selects non-streaming advancement.
                        node = await agent_run._run_node_with_hooks(  # noqa: SLF001
                            node, _stream_and_advance
                        )
                    except UserError as exc:
                        if "does not support streamed requests" not in str(exc):
                            raise
                        logger.debug("AI model does not support streaming; using request path")
                        node = await agent_run.next(node)
            if run_log is not None:
                run_log.reason = "completed"
                run_log.ended_at = time.time()
            return agent_run.result
    except BaseException:
        if run_log is not None:
            run_log.ended_at = time.time()
        raise
    finally:
        if run_log is not None:
            _finalize_pending_audits(run_log)


def is_transient_error(exc: Exception) -> bool:
    """判定瞬态 provider 异常：可安全重试的第一次模型请求失败。

    只覆盖限流（429）与服务端 5xx / 传输层错误 / 连接错误；不覆盖护栏异常
    （``TimeoutError``/``UsageLimitExceeded``，由调用方在重试前排除）。
    """
    if isinstance(exc, ModelHTTPError):
        status = getattr(exc, "status_code", None)
        return status == 429 or (isinstance(status, int) and status >= 500)
    if isinstance(exc, TransportError):
        return True
    return isinstance(exc, ConnectionError)


async def run_agent_with_retry(
    agent: Agent[AgentDeps, Any],
    prompt: UserContent | None,
    *,
    deps: AgentDeps,
    message_history: Sequence[ModelMessage] | None = None,
    deferred_tool_results: DeferredToolResults | None = None,
    conversation_id: str | None = None,
    output_type=None,
    capabilities: Sequence[Any] | None = None,
    on_event: Callable[[RunEvent], None] | None = None,
    usage_limits: UsageLimits | None = None,
    run_log: RunLog | None = None,
    max_retries: int = 2,
) -> AgentRunResult | None:
    """带 request-error 有界重试的 ``run_agent``。

    ``prompt`` 同 ``run_agent``（支持带图 vision UserContent 序列）。
    重试仅在同时满足：异常被 hook 判定 retry 或落入内置瞬态分类器、或流式空输出、
    且本次 turn 尚无工具调用（无副作用，重进 ``agent.iter`` 不会重放工具执行）、
    且未达上限。重试前按指数退避 + 抖动等待（``retry_backoff_*`` 配置）。
    护栏异常（``TimeoutError``/``UsageLimitExceeded``）不重试，直接抛出。

    **上下文溢出恢复**：当 provider 报告请求超过模型上下文窗口
    （``compaction.is_context_overflow``），且尚无工具副作用时，用
    ``compaction.compact_history(force=True)`` 强制压缩消息历史后重试
    （``compaction_overflow_retries`` 次，对齐 dsh 的 context-overflow 恢复）。
    """
    attempt = 0
    overflow_attempts = 0
    overflow_retries = int(getattr(deps.config, "compaction_overflow_retries", 1) or 0)
    while True:
        try:
            return await run_agent(
                agent,
                prompt,
                deps=deps,
                message_history=message_history,
                deferred_tool_results=deferred_tool_results,
                conversation_id=conversation_id,
                output_type=output_type,
                capabilities=capabilities,
                on_event=on_event,
                usage_limits=usage_limits,
                run_log=run_log,
            )
        except (TimeoutError, UsageLimitExceeded):
            raise
        except Exception as exc:
            no_side_effects = run_log is None or not run_log.tool_calls
            # 上下文溢出：强制压缩历史后重试（对齐 dsh context-overflow）。
            if compaction.is_context_overflow(exc):
                if (
                    no_side_effects
                    and overflow_attempts < overflow_retries
                    and message_history is not None
                ):
                    overflow_attempts += 1
                    compacted = await compaction.compact_history(
                        deps,
                        list(message_history),
                        model=getattr(agent, "model", None),
                        force=True,
                    )
                    if compacted is not None and len(compacted) < len(message_history):
                        logger.warning(
                            "AI run context overflow; compacted history scope={} messages={}→{}",
                            deps.scope_key,
                            len(message_history),
                            len(compacted),
                        )
                        message_history = compacted
                        continue
                raise
            attempt += 1
            ctx = hooks.RequestErrorContext(
                exc=exc,
                scope_key=deps.scope_key,
                provider_id=deps.telemetry.provider_id,
                surface=deps.surface,
                attempt=attempt,
                deps=deps,
            )
            decision = hooks.run_request_error_hooks(ctx)
            # 流式空输出（如网关对 stream=true 返回空流）视为可重试的瞬态失败。
            empty_output = isinstance(exc, UnexpectedModelBehavior) and (
                "without content or tool calls" in str(exc)
            )
            retryable = (
                (decision.retry or is_transient_error(exc) or empty_output)
                and no_side_effects
                and attempt <= max_retries
            )
            if not retryable:
                raise
            config = getattr(deps, "config", None)
            await asyncio.sleep(
                retry_backoff_seconds(
                    attempt,
                    base=getattr(config, "retry_backoff_base", 0.5),
                    cap=getattr(config, "retry_backoff_max", 4.0),
                )
            )
