"""工具使用审计：把 runner 收集的 ToolAudit 落库并格式化展示。

审计粒度是「一次工具调用」：工具名、类别、脱敏参数摘要、执行耗时、返回规模、
状态，以及发起该调用的模型请求的 token 用量（输入/输出/缓存读/缓存写，按同一步
多个调用均摊）。token 明细与 ``ai_usage_events`` 互补：后者按请求/对话统计，
这里按工具统计，用来回答「哪个工具在烧 token、缓存命中如何、调用是否稳定」。
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from . import store
from .deps import AgentDeps
from .runner import RunLog
from .tools import find_registration

#: 审计事件里允许出现的字段（与 store.AIToolAuditEvent 对齐）。
_FIELDS = (
    "provider_id",
    "scope_key",
    "conversation_id",
    "model",
    "surface",
    "step",
    "tool_name",
    "tool_id",
    "category",
    "args_summary",
    "status",
    "duration_ms",
    "result_chars",
    "request_tokens",
    "response_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)


def record_run(run_log: RunLog | None, deps: AgentDeps) -> None:
    """把一次 run 的工具审计写入 SQLite；无调用时零写入。

    在 chat / task / zssm 的 run 结束处调用（成功、失败、超时都记录），
    ``deps.telemetry`` 提供 provider / scope / model / conversation 归属。
    """
    if run_log is None or not run_log.tool_audits:
        return
    telemetry = getattr(deps, "telemetry", None)
    events: list[dict[str, Any]] = []
    for audit in run_log.tool_audits:
        registration = find_registration(audit.name)
        event = {
            "provider_id": getattr(telemetry, "provider_id", ""),
            "scope_key": getattr(telemetry, "scope_key", ""),
            "conversation_id": getattr(telemetry, "conversation_id", ""),
            "model": getattr(telemetry, "model", ""),
            "surface": deps.surface,
            "step": audit.step,
            "tool_name": audit.name,
            "tool_id": registration.tool_id if registration else audit.name,
            "category": registration.category if registration else "?",
            "args_summary": audit.args_summary,
            "status": audit.status,
            "duration_ms": audit.duration_ms,
            "result_chars": audit.result_chars,
            "request_tokens": audit.request_tokens,
            "response_tokens": audit.response_tokens,
            "cache_read_tokens": audit.cache_read_tokens,
            "cache_write_tokens": audit.cache_write_tokens,
        }
        events.append({field: event[field] for field in _FIELDS})
    try:
        store.record_tool_audit_events(events)
    except Exception:
        # 审计是旁路：落库失败不能影响回复/任务主流程。
        logger.opt(exception=True).warning(
            "AI 工具审计写入失败 scope={} tool_events={}",
            deps.scope_key,
            len(events),
        )


def _cache_hit_ratio(request_tokens: int, cache_read_tokens: int) -> float:
    denominator = request_tokens + cache_read_tokens
    return cache_read_tokens / denominator if denominator > 0 else 0.0


def format_tool_usage(rows: list[dict[str, Any]], *, days: int | None = None) -> str:
    """把 store.aggregate_tool_usage 的结果格式化为可读文本。"""
    if not rows:
        return "暂无工具审计记录。"
    scope_label = f"近 {days} 天" if days else "全部时间"
    totals = {
        "calls": sum(row["calls"] for row in rows),
        "ok": sum(row["ok_count"] for row in rows),
        "error": sum(row["error_count"] for row in rows),
        "aborted": sum(row["aborted_count"] for row in rows),
        "request_tokens": sum(row["request_tokens"] for row in rows),
        "response_tokens": sum(row["response_tokens"] for row in rows),
        "cache_read_tokens": sum(row["cache_read_tokens"] for row in rows),
        "cache_write_tokens": sum(row["cache_write_tokens"] for row in rows),
    }
    lines = [f"工具用量审计（{scope_label}）："]
    for row in rows:
        cache = (
            f"缓存读 {row['cache_read_tokens']:,} / 写 {row['cache_write_tokens']:,}"
            if row["cache_read_tokens"] or row["cache_write_tokens"]
            else "缓存未上报"
        )
        lines.append(
            f"- {row['tool_id']}（{row['category']}）：{row['calls']} 次"
            f"（成功 {row['ok_count']} / 失败 {row['error_count']} / 中断 {row['aborted_count']}）"
            f"，平均 {row['avg_duration_ms']:.0f} ms，返回 {row['result_chars']:,} 字符"
            f"，token 输入 {row['request_tokens']:,} / 输出 {row['response_tokens']:,}，{cache}"
        )
    hit = _cache_hit_ratio(totals["request_tokens"], totals["cache_read_tokens"])
    lines.append(
        f"合计：{totals['calls']} 次（成功 {totals['ok']} / 失败 {totals['error']} / "
        f"中断 {totals['aborted']}），token 输入 {totals['request_tokens']:,} / "
        f"输出 {totals['response_tokens']:,}，缓存读 {totals['cache_read_tokens']:,} / "
        f"写 {totals['cache_write_tokens']:,}（命中率 {hit:.1%}）"
    )
    return "\n".join(lines)
