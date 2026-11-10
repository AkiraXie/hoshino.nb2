"""工具发现：语义元信息索引与 ``search_tools`` 的本地检索实现。

渐进式披露只把常驻工具（``always_on``）直接放进请求；其余工具标
``defer_loading=True``，由 pydantic-ai 的 ``ToolSearch`` capability 暴露
``search_tools``。本模块提供该工具的检索算法与面向模型的说明文本。

检索不只看工具名：``ToolRegistration.discovery`` 里的 summary / keywords /
use_when / examples，以及工具 JSON Schema 的参数名与参数描述都会进入索引。
中文按「单字 + 相邻双字」切分，英文按字母数字词切分，因此 ``读文件`` 能命中
``file_view``（关键词「文件」），``file_view`` 也能命中自身（双词）。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from loguru import logger
from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition

from ..deps import AgentDeps

_ASCII_RE = re.compile(r"[a-z0-9]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")

#: ``search_tools`` 的模型可见说明（会原样进入工具 definition）。
TOOL_SEARCH_DESCRIPTION = (
    "按能力描述搜索当前会话里可用的其他工具。"
    "你当前只看到常驻工具；文件、浏览器、计算机操作、人设/服务管理等工具需要先搜索，"
    "匹配到的工具会在下一步自动出现在你的工具列表里，然后直接调用。"
    "queries 传 1~3 个具体关键词或短句（中文/英文均可），"
    '例如 ["读取文件"]、["浏览器 截图"]、["服务 开关"]；'
    '传 ["*"] 可列出全部可发现工具。'
    "不要重复搜索已出现的工具；没有匹配时换关键词再搜一次，仍没有就如实说明能力不可用。"
)

TOOL_SEARCH_PARAM_DESCRIPTION = (
    "搜索关键词列表。每项是一句具体的能力描述或几个关键词；"
    '多项会合并匹配。用 ["*"] 列出全部可发现工具。'
)


def _terms(text: str) -> tuple[set[str], set[str], set[str]]:
    """把文本切成 (英文词, 中文双字, 中文字) 三类检索词。"""
    lowered = text.lower()
    ascii_terms = set(_ASCII_RE.findall(lowered))
    bigrams: set[str] = set()
    chars: set[str] = set()
    for run in _CJK_RE.findall(lowered):
        chars.update(run)
        bigrams.update(run[index : index + 2] for index in range(len(run) - 1))
    return ascii_terms, bigrams, chars


def _schema_terms(schema: dict[str, Any] | None) -> str:
    """把 JSON Schema 的参数名与参数描述并入检索文本。"""
    if not isinstance(schema, dict):
        return ""
    pieces: list[str] = []
    for name, prop in (schema.get("properties") or {}).items():
        if not isinstance(prop, dict):
            pieces.append(str(name))
            continue
        pieces.append(f"{name} {prop.get('description') or ''}")
    return " ".join(pieces)


def _discovery_meta(tool: ToolDefinition) -> dict[str, Any]:
    value = (tool.metadata or {}).get("discovery")
    return value if isinstance(value, dict) else {}


def _phrases(meta: dict[str, Any]) -> tuple[str, ...]:
    values: list[str] = []
    for key in ("keywords", "examples"):
        raw = meta.get(key)
        if isinstance(raw, list | tuple):
            values.extend(str(item).lower() for item in raw if str(item).strip())
    return tuple(values)


def _document(tool: ToolDefinition) -> str:
    """一个工具的全部可检索文本（名字、描述、语义元信息、参数 schema）。"""
    meta = _discovery_meta(tool)
    parts = [
        tool.name,
        tool.description or "",
        str(meta.get("summary") or ""),
        " ".join(str(item) for item in meta.get("keywords") or ()),
        str(meta.get("use_when") or ""),
        " ".join(str(item) for item in meta.get("examples") or ()),
        str(meta.get("category") or ""),
        _schema_terms(tool.parameters_json_schema),
    ]
    return " ".join(part for part in parts if part)


def _score_tool(tool: ToolDefinition, query_text: str, query_terms) -> float:
    """按词重叠与精确短语给一个工具打分；0 表示不匹配。"""
    query_ascii, query_bigrams, query_chars = query_terms
    doc_ascii, doc_bigrams, doc_chars = _terms(_document(tool))
    score = 3.0 * len(query_ascii & doc_ascii)
    score += 2.0 * len(query_bigrams & doc_bigrams)
    score += 0.2 * len(query_chars & doc_chars)
    lowered_name = tool.name.lower()
    for phrase in _phrases(_discovery_meta(tool)):
        if phrase and phrase in query_text:
            score += 4.0
    for raw_query in query_text.split("\n"):
        query = raw_query.strip().lower()
        if not query:
            continue
        if lowered_name == query:
            score += 20.0
        elif lowered_name in query:
            score += 8.0
    return score


def search_tools(
    _ctx: RunContext[AgentDeps],
    queries: Sequence[str],
    tools: Sequence[ToolDefinition],
) -> list[str]:
    """``search_tools`` 的检索策略：返回按相关度排序的工具名。

    - ``queries`` 含 ``*`` 时直接列出全部可发现工具（方便模型浏览目录）；
    - 否则按关键词重叠与精确短语打分，只返回分数大于 0 的工具；
    - 工具集本身会按 ``max_results`` 截断，因此这里返回全部候选。
    """
    query_text = "\n".join(str(query) for query in queries).strip()
    if not query_text:
        return []
    if "*" in query_text:
        names = [tool.name for tool in tools]
        logger.debug("AI tool search list-all tools={}", len(names))
        return names
    query_terms = _terms(query_text)
    scored = [
        (score, index, tool.name)
        for index, tool in enumerate(tools)
        if (score := _score_tool(tool, query_text, query_terms)) > 0
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))
    names = [name for _, _, name in scored]
    logger.debug(
        "AI tool search query={!r} matches={}", query_text[:80], ",".join(names[:10]) or "-"
    )
    return names
