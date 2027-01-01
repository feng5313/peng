"""
Agent核心

Agent核心负责执行用户指令，协调LLM、工具和消息管理，实现完整的对话循环。
"""

import logging
import time
import traceback
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from peng.common import jsonp as json
from peng.common.colors import colorize, get_colors
from peng.config import get_path, load_config
from peng.hooks.manager import HookManager
from peng.llm.client import GLMClient
from peng.llm.token_monitor import TokenMonitor, TokenStatus
from peng.llm.tool_engine import (
    CompleteEvent,
    ContentEvent,
    MessageHistory,
    ThinkingEvent,
    ToolCallEvent,
    ToolExecutionEngine,
    ToolResultEvent,
)
from peng.skills import SkillLoader
from peng.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

# 获取颜色配置
_COLORS = get_colors()

# 🔧 事务#2694：WebUI xterm 工具结果回显最大行数（风主要求截断到10行以内）
_DISPLAY_MAX_LINES = 10


def _save_full_result(display: str, task_id: Any, tool_name: str) -> str | None:
    """🔧 事务#2694续：超长工具结果全文落盘（data/output/tool-results/）

    xterm 回显已截断，输出文件中也不含全文；将完整 display 写入
    输出目录下的 tool-results 子目录（与 task-N.out 同目录同生命周期），
    截断提示行引用该绝对路径——前端 convertFilePathsToLinks 自动将
    路径转为 OSC8 可点击链接，风主点击即在编辑器中查看全文。

    Returns:
        落盘文件的绝对路径；失败返回 None（提示行降级为无路径文案）
    """
    try:
        import re
        import time as _time

        from peng.task.output_manager import get_output_manager

        base_dir = get_output_manager().get_output_file_path(task_id).parent
        out_dir = base_dir / "tool-results"
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_tool = re.sub(r"[^a-zA-Z0-9_-]", "_", str(tool_name))[:30] or "tool"
        tid = task_id if task_id is not None else "adhoc"
        fname = f"task-{tid}-{_time.strftime('%Y%m%d-%H%M%S')}-{int(_time.time() * 1000) % 1000:03d}-{safe_tool}.txt"
        path = out_dir / fname
        path.write_text(display, encoding="utf-8", errors="replace")
        return str(path)
    except Exception as e:
        logging.getLogger(__name__).debug(f"工具结果全文落盘失败(降级为无路径提示): {e}")
        return None


def _truncate_display_lines(
    display: Any,
    max_lines: int = _DISPLAY_MAX_LINES,
    task_id: Any = None,
    tool_name: str = "",
) -> Any:
    """🔧 事务#2694：工具结果 xterm 回显截断——最多显示 max_lines 行

    WebUI xterm 终端只用于人工观察事务进度，超长工具结果（read 全文 /
    grep 海量匹配 / bash 长输出）整段回显纯属刷屏，淹没关键信息。
    截断仅影响终端回显路径（executor.write_output → 输出文件 → xterm），
    大模型仍通过 tool_engine 的 history.add_tool_result 收到完整 summary，
    上下文能力不受任何影响。

    - 超过 max_lines 行时：保留前 max_lines-1 行 + 1 行省略提示行
    - 全文同步落盘 data/output/tool-results/，提示行含绝对路径
      （xterm 中自动变为可点击链接，点击即打开编辑器查看全文）
    - 尾部追加 ANSI reset，防止截断残留的跨行颜色码泄漏污染后续输出
    """
    if not isinstance(display, str) or not display:
        return display
    lines = display.rstrip("\n").split("\n")
    if len(lines) <= max_lines:
        return display
    kept = max_lines - 1  # 留 1 行给省略提示
    saved_path = _save_full_result(display, task_id, tool_name)
    if saved_path:
        notice = f"… [结果共 {len(lines)} 行，回显截断为前 {kept} 行，全文已存: {saved_path} （点击路径查看；完整结果已提供给大模型）] \x1b[0m"
    else:
        notice = (
            f"… [结果共 {len(lines)} 行，回显截断为前 {kept} 行；完整结果已提供给大模型] \x1b[0m"
        )
    return "\n".join(lines[:kept]) + "\n" + notice


class AgentState(Enum):
    """Agent状态"""

    IDLE = "idle"  # 空闲
    THINKING = "thinking"  # 等待LLM响应
    EXECUTING = "executing"  # 执行工具
    ERROR = "error"  # 错误状态


@dataclass
class ToolResult:
    """工具执行结果"""

    tool_call_id: str  # 工具调用ID
    tool_name: str  # 工具名称
    success: bool  # 是否成功
    output: str | None  # 输出内容
    error: str | None  # 错误信息


@dataclass
class AgentAction:
    """Agent动作（用于回调）"""

    type: str  # "think" | "tool" | "response"
    content: str  # 内容
    tool_name: str | None = None  # 工具名称（type="tool"时）
    tool_args: dict | None = None  # 工具参数（type="tool"时）


class AgentError(Exception):
    """Agent执行错误"""


class MaxIterationsExceededError(AgentError):
    """超过最大迭代次数"""


@dataclass
class Chunk:
    """输出块（包含内容和类型）"""

    content: str  # 内容
    source: str = "answer"


class PengAgent:
    """
    鹏的核心Agent

    实现完整的对话循环:
    1. 添加用户消息到历史
    2. 调用LLM获取响应
    3. 如果有工具调用，执行工具并继续循环
    4. 返回最终响应
    """

    def __init__(
        self,
        message_manager=None,
    ) -> None:
        """
        初始化Agent

        Args:
            llm_client: LLM客户端实例
            tool_registry: 工具注册表实例
            system_prompt: 系统提示词（可选，默认从AGENTS.md加载）
            max_iterations: 最大迭代次数（防止无限循环，None 则从配置读取）
            config: 完整配置对象（可选）
            message_manager: 消息管理器（可选，用于钩子系统）
        """
        from peng.message.manager import MessageManager

        self.message_manager = message_manager or MessageManager()
        self.task_manager = self.message_manager.get_task_manager()

        self.config = load_config()
        self.llm = GLMClient()
        self.history = MessageHistory()
        # 从配置读取 max_iterations，优先级：参数 > 配置
        self.max_iterations = getattr(self.config, "max_iterations", 100)
        self._state = AgentState.IDLE
        self._hook_manager = None

        self.tools = ToolRegistry()
        # 注入 LLM 客户端到工具注册表，让工具可以自主使用模型
        self.tools.set_llm_client(self.llm)
        self.tools.load_builtin_tools()

        # 按配置禁用指定工具（config: tools.disabled，如禁用 shot 截屏工具）
        # 被禁用的工具不会出现在发给 LLM 的工具定义中，且调用时会被 registry.execute 拦截
        _disabled_tools = getattr(getattr(self.config, "tools", None), "disabled", None) or []
        if _disabled_tools:
            self.tools.disable(_disabled_tools)
            logger.info(f"[Agent] 已按配置禁用工具: {_disabled_tools}")

        # 设置消息管理器（用于上下文工具）
        self.tools.set_message_manager(self.message_manager)
        self.tools.set_show_tool_output(True)

        # 创建工具执行引擎
        self._engine = ToolExecutionEngine(
            llm_client=self.llm,
            tool_registry=self.tools,
            max_iterations=self.max_iterations,
            message_manager=message_manager,
        )

        # Token 监控
        self._token_monitor: TokenMonitor | None = None
        if hasattr(self.config, "token_monitor"):
            tm_config = self.config.token_monitor
            if tm_config.enabled:
                self._token_monitor = TokenMonitor(
                    max_tokens=tm_config.max_tokens,
                    warning_threshold=tm_config.warning_threshold,
                    critical_threshold=tm_config.critical_threshold,
                )

        # Skills 加载器
        self._skill_loader: SkillLoader | None = None
        self._skills: dict[str, Any] = {}
        # 🔧 事务#4035：MCP 服务管理器——按事务描述 @mcp=<name> 启用命名 MCP 服务，
        # 把远端工具注册进 self.tools；默认不启用（无 @mcp= 时零连接零注册）
        from peng.mcp.manager import MCPManager

        self._mcp_manager = MCPManager(self.tools)
        # 🔧 事务#1827：per-agent task级技能 overlay（工作nest/工作目录技能，不修改共享单例）
        self._task_skills_overlay: dict = {}
        if hasattr(self.config, "skills"):
            skills_config = self.config.skills
            if skills_config.enabled:
                self._init_skill_loader(skills_config)

    def _init_skill_loader(self, skills_config: Any) -> None:
        """
        初始化 Skills 加载器

        Args:
            skills_config: Skills 配置对象
        """
        # 获取项目根目录作为相对路径的基准
        project_root = Path.cwd()
        if self.config and hasattr(self.config, "paths"):
            project_root = Path(self.config.paths.project_root)

        # 收集所有 skills 目录
        skill_dirs = []
        for dir_path in skills_config.directories:
            # 展开 ~ 和相对路径
            p = Path(dir_path).expanduser()
            if not p.is_absolute():
                p = project_root / p
            skill_dirs.append(str(p))

        # 创建加载器
        self._skill_loader = SkillLoader(directories=skill_dirs)

        # 自动加载所有 skills（到内存，但不注入 prompt）
        if skills_config.auto_load:
            self._skills = self._skill_loader.load_all()

        # 设置全局 skill_loader 引用，供 skill 工具使用
        from peng.tools.skill import set_skill_loader

        set_skill_loader(self._skill_loader)

    def get_skill(self, name: str) -> Any | None:
        """
        获取已加载的 Skill

        Args:
            name: Skill 名称

        Returns:
            Skill 对象，不存在返回 None
        """
        return self._skills.get(name)

    def get_skill_prompt(self, name: str) -> str | None:
        """
        获取 Skill 的提示词内容

        Args:
            name: Skill 名称

        Returns:
            Skill 提示词内容，不存在返回 None
        """
        if self._skill_loader:
            return self._skill_loader.get_skill_prompt(name)
        return None

    def list_skills(self) -> list[str]:
        """
        列出所有已加载的 Skill 名称

        Returns:
            Skill 名称列表
        """
        if self._skill_loader:
            return self._skill_loader.list_skills()
        return []

    def _get_skills_discovery_prompt(self, overlay: dict | None = None) -> str:
        """
        获取 Skills Discovery 提示词（只有描述列表）

        符合 Agent Skills 标准的 Progressive Disclosure:
        1. Discovery - 此阶段，只注入 descriptions（~100 tokens）
        2. Activation - LLM 调用 skill 工具时加载完整内容
        3. Execution - 已加载的 skill 在后续对话中可用

        Args:
            overlay: per-agent task级技能映射（工作nest/工作目录技能），同名覆盖全局技能。

        Returns:
            skills 发现提示词（如果没有 skills 则返回空字符串）
        """
        if not self._skill_loader:
            return ""

        return self._skill_loader.get_discovery_prompt(overlay)

    async def _build_task_skills_overlay(self, task) -> dict:
        """构建任务所在 nest/工作目录的 task级技能 overlay（per-agent，不修改共享 SkillLoader 单例）（事务#1827）

        local nest：直接本地读取 <workdir>/skills/，经 collect_external_skills 收集；
        远程 nest：经 nest 协议远程读取（list_remote_skill_dirs + read_remote_skill_md，带缓存）。
        返回 {name: Skill} 映射作为 per-agent overlay：discovery 与 skill 工具按此覆盖同名全局技能（更具体上下文优先）。
        SkillLoader 是进程级 MetaSingleton 被同进程多 Agent 共享，绝不能写入其 _skills/_directories，否则泄漏。
        任何失败静默返回空 dict，不阻塞事务（与 AGENTS.md 加载 #1672 语义一致）。
        """
        if not self._skill_loader or not task:
            return {}

        workdir = task.get("workdir")
        if not workdir:
            return {}

        nest_name = task.get("nest") or "local"

        try:
            if nest_name == "local":
                skills_base = Path(workdir) / "skills"
                overlay = self._skill_loader.collect_external_skills([skills_base])
                if overlay:
                    logger.info(
                        f"[Agent] 已收集 local nest 工作目录技能 {list(overlay.keys())} (来源: {skills_base})"
                    )
                return overlay

            from peng.llm.client import list_remote_skill_dirs, read_remote_skill_md
            from peng.skills.loader import Skill

            names = await list_remote_skill_dirs(nest_name, workdir)
            overlay = {}
            for name in names:
                content = await read_remote_skill_md(nest_name, workdir, name)
                if not content:
                    continue
                metadata = self._skill_loader._parse_frontmatter(content, name)
                skill = Skill(
                    metadata=metadata, content=content, path=Path(workdir) / "skills" / name
                )
                overlay[name] = skill
            if overlay:
                logger.info(
                    f"[Agent] 已收集远程nest {nest_name} 工作目录技能 {list(overlay.keys())}"
                )
            return overlay

        except Exception as e:
            logger.warning(f"[Agent] 收集任务技能失败(忽略): {e}")
            return {}

    async def _ensure_task_skills_overlay(self, task) -> dict:
        """确保本次运行的 task级技能 overlay 可用（事务#2882）

        run_stream 从 task.context 恢复 history 时跳过 _prepare_prompt，若只在
        _prepare_prompt 内构建 overlay，恢复运行的 skill_overlay 恒为空 dict，
        skill 工具便只能解析全局技能（系统提示词已列出的工作目录技能报"未找到"）。
        """
        if not self._task_skills_overlay:
            self._task_skills_overlay = await self._build_task_skills_overlay(task)
        return self._task_skills_overlay

    @property
    def is_auto_mode(self) -> bool:
        """是否处于全自动模式"""
        if self.config and hasattr(self.config, "auto_mode"):
            return self.config.auto_mode.enabled
        return False

    def _load_agent_md(self) -> str:
        """加载默认系统提示"""
        from pathlib import Path

        from peng.config import load_config

        # 尝试从配置获取 AGENTS.md 路径
        config = load_config()
        agent_md = ""
        # 🔧 事务#2105：改为基于项目根目录的绝对路径解析（消除CWD依赖）。
        # 原实现用相对路径 "./AGENTS.md"，依赖进程CWD——而任务runner子进程
        # 会继承peng服务进程CWD（WebUI工作区切换set_workdir→os.chdir会改
        # 变服务进程CWD），导致远程nest事务（workdir在本地不存在，agent.
        # run_stream不chdir）回退时读到其他工作目录（如huizi）的AGENTS.md，
        # 跨工作目录污染系统提示词（@provider!锁定标记随之泄漏）。
        from peng.config import get_project_root

        project_root = Path(get_project_root())
        possible_paths = [
            project_root / "AGENTS.md",
            project_root / ".peng" / "AGENTS.md",
        ]

        for path in possible_paths:
            if path.exists():
                agent_md = path.read_text(encoding="utf-8")
                break

        return agent_md

    @property
    def state(self) -> AgentState:
        """获取当前状态"""
        return self._state

    def reset(self) -> None:
        """重置Agent状态"""
        self.history.clear()
        # 🔧 事务#4368：Agent 重置=全新开始，累计迭代数归零（compact 窗口放宽从头计；
        # history.clear 因 from_api_format 恢复路径依赖不清零，由真正的重启方负责）
        self.history._total_iterations = 0
        self._state = AgentState.IDLE
        # 🔧 事务#4035：历史清空后 MCP 摘要标记随之消失，重置 attach 状态使下次可重新启用
        mcp = getattr(self, "_mcp_manager", None)
        if mcp is not None:
            mcp.summary = ""

    def get_token_status(self) -> TokenStatus | None:
        """获取当前 token 状态"""
        if self._token_monitor:
            return self._token_monitor.check(self.history.get_token_count())
        return None

    def _get_hook_manager(self):
        """获取钩子管理器 v3.0（延迟初始化）"""
        if self._hook_manager is None:
            try:
                from pathlib import Path

                # 获取项目根目录（peng/ 目录）
                project_root = Path(__file__).parent.parent.parent.parent
                hooks_dir = project_root / "src" / "peng" / "hooks"

                logger.debug(f"[ToolEngine] 钩子目录: {hooks_dir}")

                # 创建钩子管理器
                self._hook_manager = HookManager(hooks_dir=str(hooks_dir))

                logger.debug(
                    f"[ToolEngine] 钩子管理器 v3.0 初始化成功 "
                    f"(加载了 {self._hook_manager.hooks_count} 个钩子)"
                )

            except ImportError as e:
                logger.warning(f"[ToolEngine] 钩子管理器 v3.0 不可用: {e}")
            except Exception as e:
                logger.error(
                    f"[ToolEngine] 初始化钩子管理器 v3.0 失败: {e}",
                    exc_info=True,
                )

        return self._hook_manager

    async def _prepare_prompt(self, task):
        """准备系统提示词和用户提示词

        系统提示词构成（事务#2242）：
        1. 主系统提示词：peng 项目根 AGENTS.md → 回退 prompts.jsonp 的 system_prompt
        2. skills discovery 提示词（技能清单，节省 token）
        3. task_prompt（prompt 模板）
        4. 尾部追加：事务所在 nest 工作目录的 AGENTS.md / .peng/AGENTS.md（如果存在）
           （local nest 本地直读；远程 nest 经 nest 协议读取，事务#1672 基础设施）
           ——项目特定指令位于系统提示词尾部（最靠近对话，注意力优先级最高）；
           与主系统提示词内容相同时跳过（workdir==project_root 场景防重复注入）
        """

        # 直接读取 config/prompts.jsonp
        prompts_path = get_path("prompts_json")
        with open(prompts_path, encoding="utf-8") as f:
            prompts_config = json.load(f)

        prompts_dict = prompts_config.get("prompts", prompts_config)

        # 主系统提示词：全局 AGENTS.md（项目根）→ 回退 prompts.jsonp system_prompt
        agent_md = self._load_agent_md()
        if agent_md:
            self.history.add_system(agent_md)
        else:
            system_prompt = prompts_dict["system_prompt"]["content"]
            self.history.add_system(system_prompt)

        prompt = task.get("prompt") or "task_prompt"
        if prompt in prompts_dict:
            task_prompt = prompts_dict[prompt].get("content") or prompt
        else:
            task_prompt = prompt

        # 🔧 事务#1827：构建任务所在 nest/工作目录的 task级技能 overlay（per-agent，不修改共享单例），
        # 使 discovery 提示词包含工作目录技能（task级优先于全局config技能）
        self._task_skills_overlay = await self._build_task_skills_overlay(task)

        # 注入 skills discovery 提示词（只有描述列表，节省 token）
        skills_prompt = self._get_skills_discovery_prompt(self._task_skills_overlay)
        self.history.add_system(skills_prompt)
        if task_prompt:
            self.history.add_system(task_prompt)

        # 🔧 事务#2242：读取事务所在 nest 工作目录的 AGENTS.md（如果存在），
        # 追加到系统提示词尾部（原#1672"优先替代主系统提示词"改为"尾部追加"，
        # 全局系统提示词保持完整，工作目录特定指令后置强化）
        task_agents_md = None
        try:
            from peng.llm.client import load_task_agents_md

            task_agents_md = await load_task_agents_md(task)
        except Exception as e:
            logger.warning(f"[Agent] 读取事务工作目录AGENTS.md失败(忽略): {e}")
        if task_agents_md and task_agents_md != agent_md:
            # 内容前加一行标题（事务#2770消息#13553）：标明该段为项目开发规范
            self.history.add_system(f"本项目开发规范\nAGENTS.md\n{task_agents_md}")
            logger.info(
                f"[Agent] 已追加工作目录AGENTS.md到系统提示词尾部 ({len(task_agents_md)}字符)"
            )

    async def _attach_mcp_for_task(self, task) -> None:
        """🔧 事务#4035：按事务描述 @mcp=<name> 启用 MCP 服务并把状态摘要注入系统提示词

        - 默认不启用：content 无 @mcp= 时 attach 返回空串，不建任何连接
        - 调用时机：history 恢复/构建之后（摘要写入系统提示词，须避免被 from_str 覆盖）、
          engine 读取工具定义之前
        - 幂等：已 attach（或恢复上下文时系统提示词已含摘要标记）则跳过
        - 摘要注入 history 系统提示词（含不可用服务及原因），让大模型知道哪些 MCP 工具可用
        """
        mcp = self._mcp_manager
        # 始终保存配置：即使无 @mcp=，`mcp` 工具（action=list/connect/call）也要能按需浏览/启用服务
        mcp.config = self.config
        if mcp.active or mcp.summary:
            return
        content = (task.get("content") or "") if task else ""
        if "@mcp=" not in content:
            return
        try:
            summary = await mcp.attach(self.config, content)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[Agent] MCP attach 失败（忽略，继续执行）: {e}")
            summary = f"- MCP 初始化异常：{e}"
        if not summary:
            return
        marker = "[MCP 服务已启用]"
        if marker in self.history.get_system():
            return  # 恢复路径：系统提示词已含摘要，避免重复注入
        self.history.add_system(f"{marker}\n{summary}")

    async def close_mcp(self) -> None:
        """关闭 MCP 会话并注销工具（幂等；事务进程结束/agent 重置时调用）"""
        mcp = getattr(self, "_mcp_manager", None)
        if mcp is not None:
            try:
                await mcp.close()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[Agent] MCP 关闭异常（忽略）: {e}")

    async def run_stream(
        self,
        message_id: int | None = None,
        task_id: int | None = None,
        user_prompt: str = "",
        on_action: Callable[[AgentAction], None] | None = None,
    ) -> AsyncGenerator[str | Chunk]:
        """流式执行用户指令（🔧 事务#4035：外层包装负责 MCP 会话的生命周期清理，主体见 _run_stream_body）"""
        try:
            async for chunk in self._run_stream_body(
                message_id=message_id, task_id=task_id, user_prompt=user_prompt, on_action=on_action
            ):
                yield chunk
        finally:
            # 生成器结束（CompleteEvent/异常/外部 aclose）时释放 MCP 会话（stdio 子进程/HTTP 会话）
            await self.close_mcp()

    async def _run_stream_body(
        self,
        message_id: int | None = None,
        task_id: int | None = None,
        user_prompt: str = "",
        on_action: Callable[[AgentAction], None] | None = None,
    ) -> AsyncGenerator[str | Chunk]:
        """
        流式执行用户指令

        Args:
            user_prompt: 用户输入
            on_action: 动作回调函数
            message_id: 消息ID（用于自动获取消息链上下文）

        Yields:
            响应文本块或 Chunk 对象（包含内容和类型）

        Raises:
            AgentError: 执行失败
        """
        logger.debug(
            f"[Agent.run_stream] 开始: message_id={message_id}, task_id={task_id}, user_prompt长度={len(user_prompt)}"
        )
        self._state = AgentState.THINKING
        task = self.task_manager.get_task(task_id)

        # === 修复：优先从task.context恢复history ===
        context = task.get("context")
        if context and self.history.from_str(context) and self.history.to_api_format():
            logger.debug(
                f"[Agent.run_stream] 从task.context恢复history成功（包含{len(self.history.to_api_format())}条消息）"
            )
            # 恢复成功，跳过_prepare_prompt，保持完整的对话历史
            # 🔧 事务#2882：恢复路径不走 _prepare_prompt，必须在此重建技能 overlay，
            # 否则 skill_overlay 恒为空 dict，skill 工具只能解析全局技能，
            # 系统提示词 discovery 已列出的工作目录技能会报"未找到"
            await self._ensure_task_skills_overlay(task)
        else:
            # context为空、反序列化失败、或消息为空（重启清空历史但保留统计）时，
            # 需要执行_prepare_prompt重新构建系统提示词
            # 但如果from_str已恢复累计统计（费用、token），需保留这些统计
            logger.debug(f"[Agent.run_stream] task.context不存在或消息为空，执行_prepare_prompt")
            await self._prepare_prompt(task=task)
        # 🔧 事务#4035：history 恢复/构建完成后、工具上下文设置前启用 MCP——
        # 必须在 history 恢复之后（from_str 会整体替换系统提示词，提前注入会被覆盖），
        # 且在 engine 读取 get_definitions() 之前（MCP 工具需出现在发给 LLM 的工具定义中）
        await self._attach_mcp_for_task(task)
        # 设置工具上下文
        workdir = task.get("workdir")
        if workdir:
            # 🔧 事务#2435：清理首尾空白（历史数据可能带尾部空格，进入工具context后
            # 会导致 daemon 包装 bat 的 cd /d "... " 失败、日志重定向路径无效）
            workdir = workdir.strip()
            import os

            if os.path.isdir(workdir):
                os.chdir(workdir)
        self.tools.set_context(
            message_id=message_id,
            task_id=task_id,
            task=task,
            workdir=workdir,
            nest=task.get("nest") if task else None,
            history=self.history,
            config=self.config,
            tool_engine=self._engine,
            task_manager=self.task_manager,
            # 🔧 事务#1827：per-agent task级技能 overlay，供 skill 工具解析工作nest/工作目录技能（同名覆盖全局）
            skill_overlay=self._task_skills_overlay,
            # 🔧 事务#4035：MCP 管理器，供 mcp 工具列举/连接/调用配置的 MCP 服务
            mcp_manager=self._mcp_manager,
        )

        # === 钩子系统 v3.0: Before LLM 调用 (flow: prompt) ===
        self.hook_manager = self._get_hook_manager()
        logger.debug(f" 🪝  钩子管理器状态: {self.hook_manager is not None}")

        # 跟踪是否已经输出过 thinking 内容
        has_thinking_output = False

        # 使用 engine 执行
        logger.debug(
            f"[Agent.run_stream] 准备调用 engine.run_stream, messages数量={len(self.history.to_api_format())}, tools数量={len(self.tools.get_definitions())}"
        )
        async for event in self._engine.run_stream(
            message_id=message_id,
            task_id=task_id,
            tools=self.tools.get_definitions(),
            hook_manager=self.hook_manager,
            history=self.history,
        ):
            if isinstance(event, ThinkingEvent):
                # 处理 thinking 输出（带颜色）
                if on_action:
                    on_action(AgentAction(type="think", content=event.content))
                content = event.content
                yield Chunk(content=content, source="thinking")
                has_thinking_output = True

            elif isinstance(event, ContentEvent):
                # 如果之前输出过 thinking，在正式内容前添加空行
                if has_thinking_output:
                    yield Chunk(content="\n", source="answer")
                    has_thinking_output = False

                # 处理内容输出（带颜色）
                if on_action:
                    on_action(AgentAction(type="response", content=event.content))
                content = event.content
                yield Chunk(content=content, source="answer")

            elif isinstance(event, ToolCallEvent):
                # 格式化工具调用信息
                tc = event.call
                tool_info = self._engine._format_tool_call_info(tc.name, tc.arguments)
                tool_call_color = _COLORS.agent("tool_call")
                prompt = colorize(
                    f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]🔧 工具调用:",
                    tool_call_color,
                )
                # 🔧 事务#1819：去掉开头\n（输出文件中会产生空格占位空行，
                # 是事务#1818输出空行泛滥的来源之一）
                content = f"{prompt} {tool_info}\n"
                yield Chunk(content=content, source="tool_call")

                if on_action:
                    on_action(
                        AgentAction(
                            type="tool",
                            content="",
                            tool_name=tc.name,
                            tool_args=tc.arguments,
                        )
                    )

                # 更新状态
                self._state = AgentState.EXECUTING

            elif isinstance(event, ToolResultEvent):
                tc = event.call
                # 🔧 事务#2694：回显前截断——WebUI xterm 最多显示10行，
                # 防止 read/grep/bash 超长结果刷屏（大模型仍收到完整 summary；
                # 全文落盘 tool-results/，提示行路径可点击查看）
                # 🔧 事务#2694续2（风主要求）：checklist/report 的工具返回
                # 不截断——二者是事务状态关键回执，完整性优先于防刷屏
                if tc.name not in ("checklist", "report"):
                    display = _truncate_display_lines(
                        event.display, task_id=task_id, tool_name=tc.name
                    )
                else:
                    display = event.display
                # 输出工具结果摘要到 stdout
                result_color = _COLORS.agent("result")
                prompt = "📤 命令执行结果" if tc.name in ("bash", "cmd") else "📤 工具调用结果"
                prompt = colorize(
                    f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]{prompt}:", result_color
                )
                prompt += self._engine._format_tool_result_info(tc.name, tc.arguments)

                # 注：工具级"回滚至快照"链接已废弃——每轮迭代开始的统一备份链接
                # （含完整diff预览确认框）已覆盖此功能，避免链接冗余。

                # 🔧 事务#1819：去掉开头\n与结尾多余\n（输出文件中会产生
                # 空格占位空行，是事务#1818输出空行泛滥的来源之一）
                content = f"{prompt}\n {display}\n"
                source = "bash" if tc.name in ("bash", "cmd") else "tool_result"
                yield Chunk(content=content, source=source)

                # Token 监控检查
                if self._token_monitor:
                    status = self._token_monitor.check(self.history.get_token_count())
                    if status.is_warning and on_action:
                        on_action(
                            AgentAction(
                                type="response",
                                content=f"[Token 使用: {status.usage_percent:.1f}%]",
                            )
                        )

                self._state = AgentState.THINKING

            elif isinstance(event, CompleteEvent):
                self._state = AgentState.IDLE
                logger.debug(f"[Agent.run_stream] 收到CompleteEvent")
                return
