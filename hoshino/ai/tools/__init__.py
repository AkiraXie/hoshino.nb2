"""工具注册表与动态解析。

``ToolRegistration`` 集中工具元数据：tool_id/version、分类、surface、风险基线、live-event
依赖、本地访问标记，以及供渐进式披露检索的 ``DiscoverySpec``（summary / keywords /
use_when / examples）。模型是否“看见工具”由两段解析决定：

- ``resolve_tool_registrations``：按 surface、scope binding、runtime capability 过滤，
  决定“这一轮允许哪些工具”（授权与注入分离）；
- ``build_toolset_tools``：把允许的工具包装成 ``Tool``，写入发现元信息，并给非常驻
  工具标 ``defer_loading=True``；pydantic-ai 的 ``ToolSearch`` capability 据此暴露
  ``search_tools``，被搜到的工具在下一步动态出现在请求里。

web 类别复用 pydantic-ai common_tools 的 ``Tool``；其余导出纯函数，由
``FunctionToolset`` 推断 schema 与 ``takes_ctx``。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic_ai import Tool
from pydantic_ai.capabilities import ToolSearch

from .. import prompts, skills, store
from ..deps import AgentDeps
from . import discovery
from .bot import send_message as _send_message
from .bot import service_manage as _service_manage
from .computer import bash as _bash
from .computer import file as _file
from .computer import python as _python
from .core import file_view as _file_view
from .core import image_view as _image_view
from .core import memory as _memory
from .core import now as _now
from .core import persona_manage as _persona_manage
from .core import provider_choose as _provider_choose
from .core import repo_code as _repo_code
from .skill import skill_manage as _skill_manage
from .skill import skill_read as _skill_read
from .web import browser_use as _browser_use
from .web import web_fetch as _web_fetch
from .web import web_search as _web_search

ToolCategory = Literal["core", "computer", "bot", "web", "skill"]
RiskLevel = Literal["low", "medium", "high"]
Surface = Literal["chat", "task"]

# scope 从未配置过工具类别时的安全默认：core/web/skill 可用。
_DEFAULT_CATEGORIES: frozenset[str] = frozenset({"core", "web", "skill"})


@dataclass(frozen=True, slots=True)
class DiscoverySpec:
    """工具的发现语义：不发给模型，只用于 ``search_tools`` 检索与审计展示。"""

    summary: str
    keywords: tuple[str, ...] = ()
    use_when: str = ""
    examples: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ToolRegistration:
    tool_id: str
    version: int
    tool: Tool | Callable[..., Any] | None
    category: ToolCategory
    surfaces: frozenset[Surface]
    risk: RiskLevel = "low"
    risk_for: Callable[[dict[str, Any]], RiskLevel] | None = None
    requires_live_event: bool = False
    local_access: bool = False
    # 常驻工具直接出现在请求里；False 的工具默认隐藏，经 search_tools 发现后注入。
    always_on: bool = False
    discovery: DiscoverySpec = field(default_factory=lambda: DiscoverySpec(""))

    def metadata(self) -> dict[str, Any]:
        """写进 ``ToolDefinition.metadata`` 的发现元信息（不下发模型）。"""
        return {
            "discovery": {
                "tool_id": self.tool_id,
                "version": self.version,
                "category": self.category,
                "risk": self.risk,
                "summary": self.discovery.summary,
                "keywords": list(self.discovery.keywords),
                "use_when": self.discovery.use_when,
                "examples": list(self.discovery.examples),
            }
        }


_DISCOVERY: dict[str, DiscoverySpec] = {
    "now": DiscoverySpec(
        summary="查询当前本地时间",
        keywords=("时间", "日期", "几点", "今天", "星期", "time", "date", "clock", "today"),
        use_when="需要精确的当前时刻，或把「最近/今年/现在」换算成具体日期时",
        examples=("现在几点", "今天几号"),
    ),
    "memory": DiscoverySpec(
        summary="按会话隔离的长期记忆读写",
        keywords=("记忆", "记住", "忘记", "备忘", "偏好", "memory", "remember", "forget"),
        use_when="用户要求记住/回忆跨轮信息，或需要读写当前会话的长期偏好时",
        examples=("记住我的偏好", "查看之前的记忆"),
    ),
    "persona_manage": DiscoverySpec(
        summary="管理 AI 人设（创建、更新、绑定、删除）",
        keywords=("人设", "人格", "性格", "角色", "绑定", "persona", "character"),
        use_when="用户要新建/修改人设、切换当前会话的人设或查看人设列表时",
        examples=("换一个人设", "创建傲娇人设"),
    ),
    "provider_choose": DiscoverySpec(
        summary="切换聊天模型或 provider（仅超管）",
        keywords=("模型", "切换", "选择", "服务商", "provider", "model", "switch"),
        use_when="用户要求换用另一个模型/provider 继续对话时（仅超管可用）",
        examples=("换个模型", "用 claude 回答"),
    ),
    "hoshino_nb2_code": DiscoverySpec(
        summary="查询本机器人仓库知识、命令 help 与源码",
        keywords=(
            "仓库",
            "代码",
            "命令",
            "用法",
            "帮助",
            "插件",
            "源码",
            "文档",
            "repo",
            "code",
            "help",
        ),
        use_when="用户问机器人自身功能、某条命令怎么用，需要看 USAGE/help 或仓库源码时",
        examples=("ai model reset 怎么用", "这个机器人有哪些命令"),
    ),
    "bash": DiscoverySpec(
        summary="执行 shell 命令",
        keywords=("shell", "命令", "终端", "执行", "脚本", "command", "terminal", "run"),
        use_when="需要在工作目录执行 shell 命令、查看进程或运行脚本时（高风险，需管理员开启）",
        examples=("执行 ls", "运行一个 shell 脚本"),
    ),
    "python": DiscoverySpec(
        summary="执行 Python 代码",
        keywords=("python", "代码", "运行", "计算", "脚本", "execute", "calculate"),
        use_when="需要运行 Python 片段做计算、数据处理或验证时（高风险，需管理员开启）",
        examples=("用 python 算一下", "跑一段 python 代码"),
    ),
    "file": DiscoverySpec(
        summary="工作目录内文件读写/删除/列目录",
        keywords=(
            "文件",
            "读取",
            "写入",
            "删除",
            "目录",
            "file",
            "read",
            "write",
            "delete",
            "list",
        ),
        use_when="需要修改工作目录里的文件、创建文件或删除文件时（参数级风险）",
        examples=("写一个文件", "列出目录"),
    ),
    "service_manage": DiscoverySpec(
        summary="管理本群服务开关",
        keywords=("服务", "开关", "插件", "启用", "禁用", "service", "enable", "disable"),
        use_when="用户要求开启或关闭某个机器人服务时",
        examples=("开启某服务", "关闭这个功能"),
    ),
    "send_message": DiscoverySpec(
        summary="向当前会话单向发送消息",
        keywords=("发消息", "通知", "提醒", "发送", "send", "message", "notify"),
        use_when="需要主动追问、耗时任务完成后通知，或告知工具执行结果时",
        examples=("发消息通知我", "提醒一下"),
    ),
    "web_search": DiscoverySpec(
        summary="联网搜索最新信息与事实",
        keywords=("搜索", "联网", "最新", "新闻", "查询", "web", "search", "news", "lookup"),
        use_when="需要实时信息、新闻、价格、版本、人物近况等训练数据之外的事实时",
        examples=("搜一下最新新闻", "查查当前价格"),
    ),
    "web_fetch": DiscoverySpec(
        summary="抓取网页并转为 Markdown 正文",
        keywords=("网页", "抓取", "链接", "url", "全文", "文章", "web", "fetch", "page"),
        use_when="已有具体网址、需要该页正文或细节时（PDF 用 file_view）",
        examples=("抓取这个网页", "读一下这个链接"),
    ),
    "image_view": DiscoverySpec(
        summary="读取图片 URL 并让模型直接看图",
        keywords=("图片", "看图", "图像", "截图", "照片", "image", "photo", "picture", "view"),
        use_when="用户给出图片网址，或需要模型直接理解一张网络图片时",
        examples=("看看这张图", "这个图片链接里是什么"),
    ),
    "file_view": DiscoverySpec(
        summary="查看本地附件、工作目录文件或文件 URL",
        keywords=("查看", "文件", "附件", "pdf", "文档", "图片", "file", "view", "attachment"),
        use_when="需要读取聊天附件、工作目录内的文本/HTML/PDF/图片，或工具输出落盘后的文件时",
        examples=("读取这个 pdf", "看看附件内容"),
    ),
    "browser_use": DiscoverySpec(
        summary="用 Playwright 打开网页并截图",
        keywords=("浏览器", "网页", "截图", "点击", "登录", "browser", "playwright", "screenshot"),
        use_when="静态抓取拿不到内容、页面需要 JS 渲染/交互，或需要网页截图时",
        examples=("打开这个网页截图", "用浏览器点一下"),
    ),
    "skill_read": DiscoverySpec(
        summary="读取技能的完整说明",
        keywords=("技能", "说明", "指南", "skill", "read", "guide"),
        use_when="准备使用某个已启用技能前，先读取它的完整操作说明",
        examples=("读一下这个技能", "技能怎么用"),
    ),
    "skill_manage": DiscoverySpec(
        summary="启停技能",
        keywords=("技能", "启用", "禁用", "skill", "enable", "disable", "manage"),
        use_when="用户要求开启或关闭某个技能时",
        examples=("开启某技能", "关掉这个技能"),
    ),
}


def _registration(
    tool_id: str,
    tool: Tool | Callable[..., Any] | None,
    category: ToolCategory,
    surfaces: frozenset[Surface],
    *,
    version: int = 1,
    always_on: bool = False,
    **kwargs: Any,
) -> ToolRegistration:
    """注册表条目：发现语义按 tool_id 查表，避免每条重复写一遍。"""
    return ToolRegistration(
        tool_id,
        version,
        tool,
        category,
        surfaces,
        always_on=always_on,
        discovery=_DISCOVERY[tool_id],
        **kwargs,
    )


REGISTRATIONS: tuple[ToolRegistration, ...] = (
    _registration("now", _now.now, "core", frozenset({"chat", "task"}), always_on=True),
    _registration(
        "memory",
        _memory.memory,
        "core",
        frozenset({"chat", "task"}),
        always_on=True,
        risk="medium",
    ),
    _registration(
        "persona_manage",
        _persona_manage.persona_manage,
        "core",
        frozenset({"chat", "task"}),
        risk="medium",
    ),
    _registration(
        "provider_choose",
        _provider_choose.provider_choose,
        "core",
        frozenset({"chat", "task"}),
        risk="medium",
    ),
    _registration(
        "hoshino_nb2_code",
        _repo_code.hoshino_nb2_code,
        "core",
        frozenset({"chat", "task"}),
        always_on=True,
        local_access=True,
    ),
    _registration(
        "bash",
        _bash.bash,
        "computer",
        frozenset({"chat", "task"}),
        risk="high",
        local_access=True,
    ),
    _registration(
        "python",
        _python.python,
        "computer",
        frozenset({"chat", "task"}),
        risk="high",
        local_access=True,
    ),
    _registration(
        "file",
        _file.file,
        "computer",
        frozenset({"chat", "task"}),
        risk="medium",
        risk_for=_file.risk_for_file,
        local_access=True,
    ),
    _registration(
        "service_manage",
        _service_manage.service_manage,
        "bot",
        frozenset({"chat"}),
        risk="medium",
        requires_live_event=True,
    ),
    _registration(
        "send_message",
        _send_message.send_message,
        "bot",
        frozenset({"chat"}),
        risk="medium",
        requires_live_event=True,
    ),
    _registration(
        "web_search", _web_search.tool, "web", frozenset({"chat", "task"}), always_on=True
    ),
    _registration("web_fetch", _web_fetch.tool, "web", frozenset({"chat", "task"}), always_on=True),
    _registration("image_view", _image_view.tool, "core", frozenset({"chat", "task"})),
    _registration(
        "file_view",
        _file_view.tool,
        "core",
        frozenset({"chat", "task"}),
        local_access=True,
    ),
    _registration(
        "browser_use",
        _browser_use.tool,
        "web",
        frozenset({"chat", "task"}),
        risk="medium",
        local_access=True,
    ),
    _registration(
        "skill_read",
        _skill_read.skill_read,
        "skill",
        frozenset({"chat", "task"}),
        always_on=True,
    ),
    _registration(
        "skill_manage",
        _skill_manage.skill_manage,
        "skill",
        frozenset({"chat"}),
        risk="medium",
    ),
)


def disclosure_enabled(config: Any) -> bool:
    """渐进式披露开关（``AI_TOOL_DISCLOSURE``，默认开启）。"""
    return bool(getattr(config, "tool_disclosure", True))


def _enabled_categories(scope_key: str, surface: str) -> frozenset[str]:
    """解析 scope 的启用类别：默认 core/web/skill，显式 ``on`` 叠加、``off`` 移除。

    叠加语义（而非"有显式行就整体替换默认"）：只开 computer 时基础/联网/技能
    仍保留，显式关闭某项才从默认中移除。
    """
    enabled = set(_DEFAULT_CATEGORIES)
    for binding in store.list_scope_tool_bindings(scope_key, surface):
        if binding["enabled"]:
            enabled.add(binding["category"])
        else:
            enabled.discard(binding["category"])
    return frozenset(enabled)


def resolve_tool_registrations(deps: AgentDeps) -> list[ToolRegistration]:
    """按 surface、scope binding 和 runtime capability 解析可用注册。

    - Task 恢复：只按 Task 冻结的 ``tool_profile`` 展开，不能用当前 category 重新展开。
    - chat：category 绑定（默认 core/web/skill，显式行叠加/移除）+ surface +
      live-event 依赖过滤。
    """
    if deps.task is not None:
        return [
            item
            for item in REGISTRATIONS
            if item.tool is not None and (item.tool_id, item.version) in deps.task.tool_profile
        ]

    scope_key = deps.scope_key or ""
    enabled_categories = _enabled_categories(scope_key, deps.surface)

    result: list[ToolRegistration] = []
    for item in REGISTRATIONS:
        if item.tool is None:
            continue
        if deps.surface not in item.surfaces:
            continue
        if item.category not in enabled_categories:
            continue
        if item.requires_live_event and deps.event is None:
            continue
        # 静态 high-risk 的 shell/Python 不注入 chat；file 的参数级高风险由工具内部拒绝。
        if deps.surface == "chat" and item.risk == "high":
            continue
        result.append(item)
    return result


def resolve_tools(deps: AgentDeps) -> list[Tool | Callable[..., Any]]:
    """按 surface、scope binding 和 runtime capability 解析工具（管理/展示用）。"""
    return [item.tool for item in resolve_tool_registrations(deps) if item.tool is not None]


def build_toolset_tools(deps: AgentDeps, *, disclosure: bool) -> list[Tool]:
    """把可用注册包装成带发现元信息的 ``Tool``。

    非常驻工具在 ``disclosure=True`` 时标 ``defer_loading=True``，由
    ``ToolSearch`` capability 在运行时按搜索结果显示；常驻工具始终可见。
    """
    tools: list[Tool] = []
    for item in resolve_tool_registrations(deps):
        if item.tool is None:
            continue
        if isinstance(item.tool, Tool):
            tools.append(item.tool)
            continue
        description = inspect.getdoc(item.tool) or item.discovery.summary or item.tool_id
        tools.append(
            Tool(
                item.tool,
                name=item.tool_id,
                description=description,
                metadata=item.metadata(),
                defer_loading=disclosure and not item.always_on,
            )
        )
    return tools


def build_tool_search_capability(max_results: int) -> ToolSearch:
    """构造带本地语义检索的 ``ToolSearch`` capability。

    始终注入：没有 deferred 工具时（关闭披露 / 全部常驻）零开销，不会产生
    ``search_tools``；有 deferred 工具时才暴露本地检索。
    """
    return ToolSearch(
        strategy=discovery.search_tools,
        max_results=max(1, int(max_results)),
        tool_description=discovery.TOOL_SEARCH_DESCRIPTION,
        parameter_description=discovery.TOOL_SEARCH_PARAM_DESCRIPTION,
    )


def find_registration(tool_or_name: Any) -> ToolRegistration | None:
    """按工具对象 / 名字 / tool_id 反查注册项（审计与管理展示用）。"""
    name = None
    if isinstance(tool_or_name, str):
        name = tool_or_name
    else:
        name = getattr(tool_or_name, "name", None) or getattr(tool_or_name, "__name__", None)
    for reg in REGISTRATIONS:
        if reg.tool is tool_or_name or reg.tool_id == name:
            return reg
    return None


def tool_instructions_parts(deps: AgentDeps) -> list[str]:
    """动态 toolset 的 instructions；无工具/无技能时返回空列表（persona 不污染）。

    只有确实存在 deferred 工具时才注入 ``TOOL_SEARCH_PROMPT``——与
    ``ToolSearchToolset`` 只在可搜索语料非空时才暴露 ``search_tools``` 保持一致，
    避免提示词让模型去调一个不存在的工具。
    """
    registrations = resolve_tool_registrations(deps)
    if not registrations:
        return []
    parts = [prompts.TOOL_CALL_PROMPT]
    if disclosure_enabled(deps.config) and any(not reg.always_on for reg in registrations):
        parts.append(prompts.TOOL_SEARCH_PROMPT)
    enabled_skills = skills.list_enabled(deps.scope_key or "")
    if enabled_skills:
        parts.append(prompts.build_skills_prompt(enabled_skills))
    return parts


def enabled_task_categories(scope_key: str) -> list[str]:
    """scope 在 task surface 的启用类别（capability snapshot 冻结用）。

    与 ``resolve_tool_registrations``/``freeze_tool_profile`` 同一叠加语义：
    默认 + 显式 on − 显式 off。
    """
    return sorted(_enabled_categories(scope_key, "task"))


def freeze_tool_profile(scope_key: str) -> dict[str, int]:
    """按 scope 的 task binding 展开最终 tool_id -> version profile（Task 冻结用）。

    与 ``resolve_tool_registrations`` 同一 category 解析，但展开为可持久化的
    id/version 快照；Task 恢复只按该快照展开，不受后续 binding 变化影响。
    """
    enabled_categories = _enabled_categories(scope_key, "task")
    profile: dict[str, int] = {}
    for reg in REGISTRATIONS:
        if reg.tool is None:
            continue
        if "task" not in reg.surfaces:
            continue
        if reg.category not in enabled_categories:
            continue
        profile[reg.tool_id] = reg.version
    return profile


def _tool_risk(tool_name: str, kwargs: dict[str, Any]) -> RiskLevel:
    """按 ToolRegistration 反查工具风险；risk_for 参数级判定优先。"""
    reg = find_registration(tool_name)
    if reg is None:
        return "low"
    if reg.risk_for is not None:
        try:
            return reg.risk_for(kwargs)
        except Exception:
            return reg.risk
    return reg.risk


def approval_required(ctx, tool_definition, kwargs: dict[str, Any]) -> bool:
    """ApprovalRequiredToolset 回调：决定一次 tool call 是否需要 deferred approval。

    - chat（task 为空）从不审批：high-risk 工具已静态排除，file 参数级高风险返回
      “创建 Task”的无副作用结果（chat 不使用 deferred approval）；
    - task 按冻结 approval_mode：never 不审批；always 全部审批；auto 仅 high-risk。
    """
    task = getattr(ctx.deps, "task", None)
    if task is None:
        return False
    mode = getattr(task, "approval_mode", "auto")
    if mode == "never":
        return False
    if mode == "always":
        return True
    return _tool_risk(tool_definition.name, kwargs) == "high"
