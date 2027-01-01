"""
compact 工具：清理/精简上下文中无用的超长内容（事务#2114/#2521/#3653）

两种寻址方式（二选一）：
1. id 寻址（工具结果）：大模型上一轮迭代中，超过阈值字节数（provider级
   compact_hint_threshold，默认1024字节）的工具返回结果末尾带有提示：
   " 返回结果较长（NNNN字符），如果无用或可以用总结大幅精简，请用compact工具清理或精简，id xxxx，尽量节省上下文空间！"
   其中 xxxx 为该结果的唯一4位数字ID，NNNN为该结果字符数。
2. ts+part 寻址（事务#3653，任意内容）：上下文中每条 user/tool 消息开头都带
   "[YYYY-MM-DD HH:MM:SS]" 时间戳；assistant 消息**不带**时间戳/标记（事务#3657/#3659：
   模型会模仿自身轮次上的时间戳头部，回显并陷入复读循环）。模型原则上可自行决定对上下文中
   任何内容精简：按 ts（精确到秒或分钟）+ part=user/tool 定位该时间戳消息本身；
   part=thinking/output 用"锚点 ts"——取该轮之后最近一条带时间戳消息（工具结果或 user
   消息）的时间戳，定位该轮的 assistant 思考/正式输出。替换后 user/tool 保留原时间戳，
   assistant 输出/思考为纯文本。

精简语义：
- 命中消息的对应字段整体替换为指定精简文字（多模态附件一并清除），工具调用记录和参数保持不变
- 不加 force：只能精简最近N批工具结果所在的迭代（N=llm.compact_window_iterations，
  默认3，peng.json可配；1=仅上一轮迭代），禁止跨迭代精简（保护上下文前缀缓存）；
  事务#3276：预期节省字符数>60K时窗口放宽到最多8批迭代
- 事务#4368（风主#17805）：history 总迭代次数 < llm.compact_free_window_iterations
  （默认16，peng.json可配）时不限制远迭代——按 id / ts+part 精简无需 force 即可覆盖
  全部历史迭代（事务早期上下文短、前缀缓存价值低，刚读过的远迭代长结果正是要精简的
  对象）；当前迭代的工具结果仍不可精简（模型尚未见过）。
- force（事务#3653）：无视迭代次数限制，加force无限制。是否使用由模型自行判断：仅当目标
  属于"有混淆判断风险的垃圾上下文"（已被推翻/过时的结论、误读的数据、会误导当前判断的
  信息）才强制精简；代价是该位置之后的上下文前缀缓存失效，单纯为省空间不要用force。
  按 id 寻址时当前迭代（模型尚未见过）的工具结果仍不可精简；按 ts 寻址时当前迭代注入的
  user 消息（模型已见过且知道时间戳）在 force 下可精简。

注意（事务#2521）：ID只在结果返回入历史后才存在，不能预判同批次并行调用的
read等工具即将返回结果的ID；错误消息中id以"id#xxxx"格式书写，避免构成
marker子串被后续同id精简误命中。

clear_thinking（事务#3679，风主#17302）：clear_thinking=true 时无需 id/ts/replace/force，
一次性清空全部历史 assistant 消息的思考内容（reasoning_content 置空串）。上下文达
compact_hint_high_ratio 提醒后的标准流程：①模型先用 checklist 详细记录重要决策依据与
结论；②调用 compact(clear_thinking=true) 清空历史思考。引擎在该调用后按精简后的上下文
估算判断：低于 compact_hint_low_ratio → 清除"已提醒"标记，可再次触发提醒
（ToolExecutionEngine._after_compact_clear_thinking）。
"""

import logging
import re
from typing import Any

from peng.config.loader import load_config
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
上下文中每条 user/tool 消息开头都带 [时间戳]；assistant 消息不带时间戳（避免模型模仿时间戳导致复读）。
- clear_thinking=true：一次性清空全部历史思考内容（所有 assistant 消息的 reasoning_content 替换为空字符串），无需 id/ts/replace/force。上下文紧张提醒后的标准流程：先用 checklist 详细记录所有重要决策依据和结论，记录完成后再调用本模式清空历史思考（思考清空后不可恢复）
- 寻址（二选一）：id=工具结果末尾提示中的4位数字ID；ts=消息开头的时间戳（可只到分钟，如 2026-12-22 04:30）+ part：user/tool=该时间戳消息本身；thinking/output=该时间戳消息（工具结果或user消息）之前最近一轮 assistant 的思考/正式输出；缺省=user/tool 正文。原则上上下文中任何内容都可由你决定精简
- 不加force：只能精简最近3次迭代（llm.compact_window_iterations可配）内的内容，不能跨迭代精简；按id精简工具结果预期节省超过60K字符时放宽到最多8次迭代
- 事务#4368：history总迭代次数小于16（llm.compact_free_window_iterations可配）时不限制远迭代——早期阶段的远迭代id/ts无需force即可精简，不要为此加force
- force（自行判断，默认false）：无视迭代次数限制，加force无限制。仅当目标属于有混淆判断风险的垃圾上下文（已被推翻/过时的结论、误读的数据、会误导当前判断的错误信息）时置true；代价是该位置之后的上下文前缀缓存失效，单纯为了节省空间不要用
- 对后续工作有用的内容（如稍后需要引用的代码/命令输出内容）不要清理
"""

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "clear_thinking": {
                    "type": "boolean",
                    "description": (
                        "默认false。true=清空全部历史思考内容（所有 assistant 消息的 reasoning_content "
                        "替换为空字符串），此模式无需 id/ts/replace/force。上下文紧张提醒后：先用 checklist "
                        "详细记录所有重要决策依据和结论，记录完成后再置true调用（思考清空后不可恢复）"
                    ),
                },
                "id": {
                    "type": "string",
                    "description": (
                        "按id寻址（与ts二选一；clear_thinking=true 时忽略）：要精简工具结果的4位数字ID"
                        "（来自工具结果末尾提示中的 id xxxx）"
                    ),
                },
                "ts": {
                    "type": "string",
                    "description": (
                        "按时间戳寻址（与id二选一；clear_thinking=true 时忽略）：user/tool 消息开头的时间戳，如 2026-12-22 04:30:29"
                        "（可只到分钟 2026-12-22 04:30，取该分钟内最后一条）；需配合 part 指定部位。"
                        "part=thinking/output 时给该轮之后最近一条带时间戳消息（工具结果或user消息）的 ts"
                    ),
                },
                "part": {
                    "type": "string",
                    "enum": ["user", "thinking", "output", "tool"],
                    "description": (
                        "配合ts：消息部位。user=该时间戳的用户消息；tool=该时间戳的工具结果"
                        "（同秒并行取最后一条，工具结果优先用id）；thinking/output=该时间戳消息之前"
                        "最近一轮 assistant 的思考/正式输出（assistant 本身不带时间戳）；"
                        "缺省=该时间戳的 user/tool 消息正文"
                    ),
                },
                "replace": {
                    "type": "string",
                    "description": (
                        "替换文字（按 id/ts 寻址精简时必填；clear_thinking=true 时不需要，"
                        "思考内容固定替换为空字符串）。例1：“无用信息”；例2：“内容精简：<精简内容>”"
                    ),
                },
                "force": {
                    "type": "boolean",
                    "description": (
                        "默认false。仅当目标在迭代窗口之外且属于有混淆判断风险的垃圾上下文"
                        "（已被推翻/过时的结论、会误导当前判断的信息）时置true："
                        "强制精简，无视迭代次数限制（代价：该位置之后的上下文前缀缓存失效）。"
                        "单纯节省空间不要用；history总迭代次数小于16时本就不限制远迭代，无需force"
                    ),
                },
            },
            # replace 仅在按 id/ts 寻址精简时必填（clear_thinking 模式不需要），由 execute 校验
            "required": [],
        }

    async def execute(
        self,
        id: str | None = None,  # noqa: A002 - 工具参数名与API约定一致
        replace: str | None = None,
        force: bool = False,
        ts: str | None = None,
        part: str | None = None,
        clear_thinking: bool = False,
    ) -> str:
        """
        clear_thinking=true 清空全部历史思考；否则按id（工具结果）或 ts+part（任意消息）精简上下文内容

        Args:
            id: 4位数字ID（来自工具结果末尾compact提示中的 "id xxxx"），与 ts 二选一
            replace: 替换文字（按 id/ts 寻址时必填；clear_thinking 模式不需要）
            force: True=无视迭代窗口限制强制精简（跨迭代）
            ts: 消息开头的时间戳（精确到秒或分钟），与 id 二选一
            part: 配合 ts：user/thinking/output/tool（缺省=任意正文）
            clear_thinking: True=清空全部历史 assistant 消息的思考内容（忽略 id/ts/replace/force）

        Returns:
            精简结果说明（成功或错误信息）
        """
        history = self.get_context("history")
        if history is None or not hasattr(history, "compact_by_id"):
            return "错误：compact工具不可用（未获取到消息历史上下文）。"

        # 布尔归一：模型偶尔以字符串传"true"/"false"，bool("false")为真会误触force
        force = str(force).strip().lower() in ("true", "1", "yes", "on")

        if str(clear_thinking).strip().lower() in ("true", "1", "yes", "on"):
            # 🔧 事务#3679：一次性清空全部历史思考（引擎在执行后按精简后上下文决定是否清除提醒标记）
            # 🔧 事务#3938（风主#17490/#17558）：保留最近 N 条带思考的 assistant（llm.
            # compact_clear_thinking_keep_recent）作为思考模式锚点——Qwen 全部清空后将不再思考
            try:
                try:
                    keep_recent = int(
                        getattr(load_config().llm, "compact_clear_thinking_keep_recent", 5)
                    )
                except Exception:
                    keep_recent = 5
                success, message = history.clear_all_thinking(
                    keep_recent=keep_recent if keep_recent > 0 else 0
                )
            except Exception as e:
                logger.error(f"[CompactTool] 清空历史思考失败: {e}")
                return f"错误：清空历史思考失败: {e}"
        elif ts is not None and str(ts).strip():
            # 🔧 事务#3653：ts+part 寻址任意消息（user/assistant thinking/output/tool）
            if replace is None:
                return (
                    "错误：需要 replace（替换文字）指定精简后的内容；"
                    "若要清空全部历史思考内容请改用 clear_thinking=true。"
                )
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
                    "配合 part=user/thinking/output/tool）指定精简目标；或 clear_thinking=true 清空全部历史思考。"
                )
            if not re.fullmatch(r"\d{4}", compact_id):
                return f"错误：id必须为4位数字（收到 '{compact_id}'）。"
            if replace is None:
                return (
                    "错误：需要 replace（替换文字）指定精简后的内容；"
                    "若要清空全部历史思考内容请改用 clear_thinking=true。"
                )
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
