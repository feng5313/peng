"""
compact 工具：清理/精简上下文中无用的超长内容（事务#2114/#2521/#3653）

两种寻址方式（二选一）：
1. id 寻址（工具结果）：大模型上一轮迭代中，超过阈值字节数（provider级
   compact_hint_threshold，默认1024字节）的工具返回结果末尾带有提示：
   " 返回结果较长（NNNN字符），如果无用或可以用总结大幅精简，请用compact工具清理或精简，id xxxx，尽量节省上下文空间！"
   其中 xxxx 为该结果的唯一4位数字ID，NNNN为该结果字符数。
2. ts+part 寻址（事务#3653，任意消息）：上下文中每条 user/assistant/tool 消息开头都带
   "[YYYY-MM-DD HH:MM:SS]" 时间戳；assistant 消息正文带 "output: " 标记（无正文的纯
   tool_calls 轮仅有该头部）。模型原则上可自行决定对上下文中任何内容精简：按 ts
   （精确到秒或分钟）+ part=user/thinking/output/tool 指定目标。thinking 本身不带可见
   标记（事务#3657：模型会模仿渲染回 prompt 的头部导致逐轮嵌套），用同一轮 assistant
   消息 "[ts] output:" 头部的时间戳 + part=thinking 寻址。替换后正文保留原时间戳与标记。

精简语义：
- 命中消息的对应字段整体替换为指定精简文字（多模态附件一并清除），工具调用记录和参数保持不变
- 不加 force：只能精简最近N批工具结果所在的迭代（N=llm.compact_window_iterations，
  默认3，peng.json可配；1=仅上一轮迭代），禁止跨迭代精简（保护上下文前缀缓存）；
  事务#3276：预期节省字符数>60K时窗口放宽到最多8批迭代
- force（事务#3653）：无视迭代次数限制，加force无限制。是否使用由模型自行判断：仅当目标
  属于"有混淆判断风险的垃圾上下文"（已被推翻/过时的结论、误读的数据、会误导当前判断的
  信息）才强制精简；代价是该位置之后的上下文前缀缓存失效，单纯为省空间不要用force。
  按 id 寻址时当前迭代（模型尚未见过）的工具结果仍不可精简；按 ts 寻址时当前迭代注入的
  user 消息（模型已见过且知道时间戳）在 force 下可精简。

注意（事务#2521）：ID只在结果返回入历史后才存在，不能预判同批次并行调用的
read等工具即将返回结果的ID；错误消息中id以"id#xxxx"格式书写，避免构成
marker子串被后续同id精简误命中。
"""

import logging
import re
from typing import Any

from peng.tools.base import Tool

logger = logging.getLogger(__name__)


class CompactTool(Tool):
    """清理/精简上下文中无用的超长内容（工具结果按id，任意消息按ts+part），节省上下文空间。"""

    @property
    def name(self) -> str:
        return "compact"

    @property
    def description(self) -> str:
        return """如果上下文中有较长无用或可被大幅精简的信息，用此工具清理或精简之，节省上下文空间。
上下文中每条 user/assistant/tool 消息开头都带 [时间戳]；assistant 消息正文带 output: 标记（无正文的纯工具调用轮仅有该头部），同一轮的 thinking 用相同时间戳 + part=thinking 指定。
- 寻址（二选一）：id=工具结果末尾提示中的4位数字ID；ts=消息开头的时间戳（可只到分钟，如 2026-12-22 04:30）+ part=user/thinking/output/tool（缺省=任意消息正文，不含thinking）。原则上上下文中任何内容都可由你决定精简
- 不加force：只能精简最近3次迭代（llm.compact_window_iterations可配）内的内容，不能跨迭代精简；按id精简工具结果预期节省超过60K字符时放宽到最多8次迭代
- force（自行判断，默认false）：无视迭代次数限制，加force无限制。仅当目标属于有混淆判断风险的垃圾上下文（已被推翻/过时的结论、误读的数据、会误导当前判断的错误信息）时置true；代价是该位置之后的上下文前缀缓存失效，单纯为了节省空间不要用
- 对后续工作有用的内容（如稍后需要引用的代码/命令输出内容）不要清理
"""

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": (
                        "按id寻址（与ts二选一）：要精简工具结果的4位数字ID"
                        "（来自工具结果末尾提示中的 id xxxx）"
                    ),
                },
                "ts": {
                    "type": "string",
                    "description": (
                        "按时间戳寻址（与id二选一）：要精简的消息开头的时间戳，如 2026-12-22 04:30:29"
                        "（可只到分钟 2026-12-22 04:30，取该分钟内最后一条）；需配合 part 指定部位，"
                        "part=thinking 时给同一轮 assistant 消息 output: 头部的时间戳"
                    ),
                },
                "part": {
                    "type": "string",
                    "enum": ["user", "thinking", "output", "tool"],
                    "description": (
                        "配合ts：消息部位。user=用户消息正文；thinking=assistant该轮思考；"
                        "output=assistant正式输出；tool=工具结果（同秒并行结果取最后一条，工具结果优先用id）；"
                        "缺省=任意消息正文（不含thinking）"
                    ),
                },
                "replace": {
                    "type": "string",
                    "description": "替换文字。例1：“无用信息”；例2：“内容精简：<精简内容>”",
                },
                "force": {
                    "type": "boolean",
                    "description": (
                        "默认false。仅当目标在迭代窗口之外且属于有混淆判断风险的垃圾上下文"
                        "（已被推翻/过时的结论、会误导当前判断的信息）时置true："
                        "强制精简，无视迭代次数限制（代价：该位置之后的上下文前缀缓存失效）。"
                        "单纯节省空间不要用"
                    ),
                },
            },
            "required": ["replace"],
        }

    async def execute(
        self,
        id: str | None = None,  # noqa: A002 - 工具参数名与API约定一致
        replace: str = "",
        force: bool = False,
        ts: str | None = None,
        part: str | None = None,
    ) -> str:
        """
        按id（工具结果）或 ts+part（任意消息）精简上下文内容

        Args:
            id: 4位数字ID（来自工具结果末尾compact提示中的 "id xxxx"），与 ts 二选一
            replace: 替换文字
            force: True=无视迭代窗口限制强制精简（跨迭代）
            ts: 消息开头的时间戳（精确到秒或分钟），与 id 二选一
            part: 配合 ts：user/thinking/output/tool（缺省=任意正文）

        Returns:
            精简结果说明（成功或错误信息）
        """
        history = self.get_context("history")
        if history is None or not hasattr(history, "compact_by_id"):
            return "错误：compact工具不可用（未获取到消息历史上下文）。"

        # 布尔归一：模型偶尔以字符串传"true"/"false"，bool("false")为真会误触force
        force = str(force).strip().lower() in ("true", "1", "yes", "on")

        if ts is not None and str(ts).strip():
            # 🔧 事务#3653：ts+part 寻址任意消息（user/assistant thinking/output/tool）
            try:
                success, message = history.compact_by_ts(ts, part, replace, force=force)
            except Exception as e:
                logger.error(f"[CompactTool] 按ts精简失败: {e}")
                return f"错误：精简失败: {e}"
        else:
            compact_id = str(id or "").strip()
            if not compact_id:
                return (
                    "错误：需要 id（工具结果末尾提示中的4位数字ID）或 ts（消息开头的时间戳，"
                    "配合 part=user/thinking/output/tool）指定精简目标。"
                )
            if not re.fullmatch(r"\d{4}", compact_id):
                return f"错误：id必须为4位数字（收到 '{compact_id}'）。"
            try:
                success, message = history.compact_by_id(compact_id, replace, force=force)
            except Exception as e:
                logger.error(f"[CompactTool] 精简失败: {e}")
                return f"错误：精简失败: {e}"

        if success:
            logger.info(f"[CompactTool] {message}")
        else:
            logger.warning(f"[CompactTool] {message}")
        return message


# 导出工具实例
COMPACT_TOOL = CompactTool()
