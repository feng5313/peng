"""
工具基类

定义工具的基本接口。
支持双通道输出：summary（返回给 LLM）和 display（打印到终端）。
"""
from __future__ import annotations

import copy
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


class ToolError(Exception):
    """工具执行错误"""


@dataclass
class DualOutput:
    """
    双通道输出 - 分离 LLM 上下文和终端显示

    用于工具返回大量数据时，避免污染 LLM 上下文：
    - summary: 精简信息，发送给 LLM（进入对话历史）
    - display: 完整内容，仅打印到终端（不进入 LLM 上下文）
    - attachments: 附件列表（图片、PDF等二进制文件）

    示例:
        return DualOutput(
            summary="成功写入文件: src/main.py (+10/-5 lines)",
            display=colored_diff  # 带颜色的完整 diff
        )

    照搬 opencode read.ts 的图片/PDF 支持:
        return DualOutput(
            summary="Image read successfully",
            attachments=[{
                "type": "file",
                "mime": "image/png",
                "url": "data:image/png;base64,..."
            }]
        )
    """

    summary: str  # 返回给 LLM 的精简摘要
    display: str | None = None  # 打印到终端的完整内容（可选）
    attachments: list[dict[str, str]] | None = field(default_factory=list)  # 附件列表

    def __str__(self) -> str:
        """默认字符串表示返回摘要"""
        return self.summary


# report 工具成功时的 summary 标记（单一事实源）
# hooks/report.py 的 after-hook 依赖此标记判断"工作汇报成功，强制结束事务"。
# ⚠️ 修改此值必须保持钩子与工具两端一致，否则会导致 report 后事务
#    永远不结束（无限循环，参见事务#1711 对 task#2 无限循环的修复）。
REPORT_SUCCESS_SUMMARY = "✅  report工具调用成功。"


# ---------------------------------------------------------------------------
# 工具参数长度限制（单一事实源：工具层与引擎层共用同一套常量和规则）
#
# 超长参数在引擎执行前统一拦截：拒绝执行 + 把历史中的超长参数替换为占位符，
# 避免每次请求都把几十 KB 的命令行/purpose 原样塞进上下文。
# ---------------------------------------------------------------------------
PURPOSE_MIN_LEN = 4  # purpose 最少字符数
PURPOSE_MAX_LEN = 200  # purpose 最多字符数
COMMAND_MAX_BYTES = 4096  # bash/daemon 的 command 最大 UTF-8 字节数

ARGS_TOO_LONG_PLACEHOLDER = "参数超长被拒绝"  # 超长参数字段在历史中的占位符
PURPOSE_TOO_LONG_PLACEHOLDER = "目的超长被拒绝"  # 超长 purpose 在历史中的占位符


def validate_purpose(purpose: Any, action: str, target: str, example: str) -> str:
    """校验 purpose 是否为 4-200 个字符（非字符串视为空），不合法抛 ToolError

    Args:
        purpose: 大模型传入的 purpose 参数
        action: 被拒绝的动作名，如 "命令"/"写入"/"编辑"/"行编辑"
        target: 动作对象，如 "运行该命令"/"写入该文件"/"本次编辑"
        example: 正确示例，如 "查看当前目录下的文件列表"

    Returns:
        strip 后的 purpose
    """
    text = purpose.strip() if isinstance(purpose, str) else ""
    if len(text) < PURPOSE_MIN_LEN or len(text) > PURPOSE_MAX_LEN:
        raise ToolError(
            f"{action}被拒绝：必须通过 purpose 参数简明扼要地说明{target}的目的"
            f"（{PURPOSE_MIN_LEN}-{PURPOSE_MAX_LEN}字符）。"
            f"请说明你为什么要{target}，例如 purpose='{example}'。"
        )
    return text


def validate_command_length(command: str, tool_name: str = "bash") -> None:
    """校验命令行不超过 COMMAND_MAX_BYTES 字节（UTF-8），超长抛 ToolError

    引擎层已先行拦截超长命令；本函数是工具被直接调用时的最后一道防线。
    """
    size = len(command.encode("utf-8"))
    if size > COMMAND_MAX_BYTES:
        raise ToolError(
            f"{tool_name} 拒绝执行：command 长度 {size} 字节超过上限 {COMMAND_MAX_BYTES} 字节（UTF-8）。"
            "请把长脚本/长内容先用 write 工具写入临时文件再执行，或拆分为多条短命令。"
        )


def check_args_too_long(tool: Tool | None, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """引擎执行前的统一超长检查（只查"超长"；缺失/过短由各工具自行校验）

    规则：
        - 任意工具的 purpose：字符数 > PURPOSE_MAX_LEN
        - 工具 ARG_BYTE_LIMITS 声明的字段（bash/daemon 的 command）：UTF-8 字节数 > 上限

    Returns:
        None 表示通过；否则返回 (给大模型的报错, 替换为占位符后的参数副本)
    """
    errors: list[str] = []
    shrunk: dict[str, Any] = dict(arguments)
    for arg_name, limit in (tool.ARG_BYTE_LIMITS if tool is not None else {}).items():
        value = arguments.get(arg_name)
        if isinstance(value, str):
            size = len(value.encode("utf-8"))
            if size > limit:
                shrunk[arg_name] = ARGS_TOO_LONG_PLACEHOLDER
                errors.append(f"{arg_name} 长度 {size} 字节超过上限 {limit} 字节（UTF-8）")
    purpose = arguments.get("purpose")
    if isinstance(purpose, str) and len(purpose) > PURPOSE_MAX_LEN:
        shrunk["purpose"] = PURPOSE_TOO_LONG_PLACEHOLDER
        errors.append(
            f"purpose 长度 {len(purpose)} 字符超过上限 {PURPOSE_MAX_LEN} 字符"
            f"（{PURPOSE_MIN_LEN}-{PURPOSE_MAX_LEN}字符）"
        )
    if not errors:
        return None
    tool_name = getattr(tool, "name", None) or "工具"
    error = (
        f"❌ {tool_name} 拒绝执行：" + "；".join(errors) + "。"
        "请精简参数后重试（长脚本/长内容先用 write 工具写入临时文件再执行，或拆分为多条短命令）。"
    )
    return error, shrunk


ERROR_ARGS_MAX_BYTES = 2048  # 返回错误的工具调用：保存在上下文中的参数总量上限（字节）
ARGS_TRUNCATED_MARK = "超长已截断..."  # 错误调用超长参数截断后的尾部标记


def args_bytes(arguments: Any) -> int:
    """参数按历史存储格式（json.dumps ensure_ascii=False）序列化后的 UTF-8 字节数"""
    return len(json.dumps(arguments, ensure_ascii=False).encode("utf-8"))


def _collect_strings(node: Any, path: tuple) -> list[tuple[tuple, str]]:
    """递归收集 node 中所有字符串叶子及其路径"""
    found: list[tuple[tuple, str]] = []
    if isinstance(node, str):
        found.append((path, node))
    elif isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, (str, dict, list)):
                found.extend(_collect_strings(value, path + (key,)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            if isinstance(value, (str, dict, list)):
                found.extend(_collect_strings(value, path + (index,)))
    return found


def _set_path(root: Any, path: tuple, value: Any) -> None:
    """按路径设置嵌套结构中的叶子值"""
    node = root
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value


def shrink_args_to_budget(arguments: dict[str, Any], max_bytes: int = ERROR_ARGS_MAX_BYTES) -> dict[str, Any] | None:
    """把参数总量压缩到 max_bytes 字节以内；未超预算返回 None，否则返回压缩后的新副本

    策略：递归收集所有字符串叶子，按字节长度降序先把最长的替换为 ARGS_TRUNCATED_MARK 直到达标；
    再按同样顺序把被截断的字段在剩余预算内恢复最长前缀（尾部保留标记，按字符切分不破坏多字节字符）。
    非字符串内容保持不变。若所有字符串都只剩标记仍超预算（极少见），整体替换为 {"参数": 标记}。
    """
    if args_bytes(arguments) <= max_bytes:
        return None
    shrunk = copy.deepcopy(arguments)
    strings = sorted(_collect_strings(shrunk, ()), key=lambda kv: len(kv[1].encode("utf-8")), reverse=True)
    truncated: list[tuple[tuple, str]] = []
    for path, text in strings:
        if args_bytes(shrunk) <= max_bytes:
            break
        _set_path(shrunk, path, ARGS_TRUNCATED_MARK)
        truncated.append((path, text))
    for path, text in truncated:
        room = max_bytes - args_bytes(shrunk)  # 标记本身已计入当前大小
        if len(text.encode("utf-8")) <= room:
            _set_path(shrunk, path, text)  # 预算足够则完整恢复
            continue
        # 二分：在 room 字节内保留最长前缀
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if len(text[:mid].encode("utf-8")) <= room:
                lo = mid
            else:
                hi = mid - 1
        _set_path(shrunk, path, text[:lo] + ARGS_TRUNCATED_MARK)
    if args_bytes(shrunk) > max_bytes:
        return {"参数": ARGS_TRUNCATED_MARK}
    return shrunk


def is_error_result(result: Any) -> bool:
    """判断工具返回结果是否为错误（用于决定是否压缩该调用在历史中的参数）

    约定：
        - DualOutput：summary 或 display 命中字符串规则
        - str：以 ❌ 开头 / 含 "工具执行失败" / 可解析为含 error 键的 JSON 对象
    """
    texts: list[str] = []
    if isinstance(result, DualOutput):
        texts = [result.summary or "", result.display or ""]
    elif isinstance(result, str):
        texts = [result]
    for text in texts:
        stripped = text.strip()
        if not stripped:
            continue
        if stripped.startswith("❌") or "工具执行失败" in stripped:
            return True
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(obj, dict) and "error" in obj:
                return True
    return False


class Tool(ABC):
    """工具基类"""

    # 工具别名列表（子类可覆盖）
    # 别名用于在注册表中注册多个名称指向同一个工具实例
    # 例如 BashTool 在 Windows 平台暴露为 "cmd"，但注册主名称为 "bash"
    ALIASES: tuple[str, ...] = ()

    # 参数字节上限（字段名 → 最大 UTF-8 字节数），引擎执行前统一拦截超长参数。
    # 例如 bash/daemon: {"command": COMMAND_MAX_BYTES}；未声明的字段不限制（write 的 content 可合法超长）。
    ARG_BYTE_LIMITS: dict[str, int] = {}

    def __init__(self):
        """初始化工具基类"""
        self._llm_client = None
        self._context: dict[str, Any] = {}  # 工具上下文（message_id, task_id等）

    def set_context(self, **kwargs) -> None:
        """
        设置工具上下文

        Args:
            **kwargs: 上下文键值对（如message_id=123, task_id=456）
        """
        self._context.update(kwargs)

    def get_context(self, key: str) -> Any | None:
        """
        获取工具上下文

        Args:
            key: 上下文键名

        Returns:
            上下文值，不存在则返回None
        """
        return self._context.get(key)

    def set_llm_client(self, client) -> None:
        """
        注入LLM客户端

        工具内部可以调用 self._llm_client 使用模型。
        工具可以自行决定使用大模型还是小模型。

        Args:
            client: LLM客户端实例
        """
        self._llm_client = client

    @property
    def llm_client(self):
        """
        获取LLM客户端

        Returns:
            LLM客户端实例，未注入则返回None
        """
        return self._llm_client

    @property
    @abstractmethod
    def name(self) -> str:
        """工具名称（可能动态变化，如 bash/cmd）"""

    @property
    def primary_name(self) -> str:
        """工具注册主名称（固定不变，用于注册表 key）
        
        默认实现：返回第一个非动态的名称。
        如果工具的 name 是动态的（如 BashTool 根据 nest 平台变化），
        子类应覆盖此属性返回固定名称。
        """
        return self.name

    @property
    @abstractmethod
    def description(self) -> str:
        """工具描述"""

    @property
    @abstractmethod
    def parameters(self) -> dict[str, Any]:
        """参数定义（JSON Schema格式）"""

    @abstractmethod
    async def execute(self, **kwargs: Any) -> Any:
        """
        执行工具

        Args:
            **kwargs: 工具参数

        Returns:
            执行结果

        Raises:
            ToolError: 执行失败
        """

    def to_openai_format(self) -> dict[str, Any]:
        """
        转换为OpenAI工具格式

        Returns:
            OpenAI格式的工具定义
        """
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }
