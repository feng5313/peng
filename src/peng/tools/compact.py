"""
compact 工具：清理/精简最近N次迭代中无用的超长工具返回结果（事务#2114/#2521）

大模型上一轮迭代中，超过阈值字节数（provider级 compact_hint_threshold，
默认1024字节）的工具返回结果末尾带有提示：
" 返回结果较长（NNNN字符），如果无用或可以用总结大幅精简，请用compact工具清理或精简，id xxxx，尽量节省上下文空间！"
其中 xxxx 为该结果的唯一4位数字ID，NNNN为该结果字符数。

模型确认某段带此提示的结果对后续工作无用（或可大幅精简）时，调用本工具按id精简：
- tool 消息的 content 整体替换为指定精简文字，工具调用记录和参数保持不变
- 可精简范围=最近N批工具结果所在的迭代（N=llm.compact_window_iterations，
  默认3，peng.json可配；1=仅上一轮迭代），禁止跨迭代精简（保护上下文前缀缓存）；
  事务#3276：预期节省字符数>60K时窗口放宽到最多8批迭代
- 事务#3653：force=true 无视迭代窗口限制，强制精简更早迭代的结果。是否使用由
  模型自行判断：仅当旧结果属于"有混淆判断风险的垃圾上下文"（已被推翻/过时的
  结论、误读的数据、会误导当前判断的信息）才强制精简；代价是该位置之后的上下文
  前缀缓存失效，单纯为省空间不要用force。当前迭代的工具结果与compact自身结果
  在任何模式下都不可精简。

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
    """清理/精简最近N次迭代中无用的超长工具结果，节省上下文空间。"""

    @property
    def name(self) -> str:
        return "compact"

    @property
    def description(self) -> str:
        return """如果上一轮工具调用的返回结果中有较长无用或可被大幅精简的信息，用此工具清理或精简之，节省上下文空间。
- 只能清理或精简最近3次迭代（llm.compact_window_iterations可配）的工具结果，不能跨迭代清理；预期节省超过60K字符时放宽到最多8次迭代
- 对后续工作有用的结果（如稍后需要引用的代码/命令输出内容）不要清理
- force（自行判断，默认false）：迭代窗口之外更早的结果，若属于有混淆判断风险的垃圾上下文（已被推翻/过时的结论、误读的数据、会误导当前判断的错误信息），留着会干扰判断时置true强制精简，无视迭代次数限制；代价是该位置之后的上下文前缀缓存失效增加token消耗（但若能有效减少误判应该能减少token消耗），单纯为了节省空间不要用
"""

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "要精简工具结果的4位数字ID（来自工具结果末尾提示中的 id xxxx）",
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
                        "强制精简，无视迭代次数限制（代价：该位置之后的上下文缓存失效增加token消耗）。"
                        "单纯节省空间不要用"
                    ),
                },
            },
            "required": ["id", "replace"],
        }

    async def execute(self, id: str, replace: str, force: bool = False) -> str:  # noqa: A002 - 工具参数名与API约定一致
        """
        按id精简上一轮迭代的工具返回结果

        Args:
            id: 4位数字ID（来自工具结果末尾compact提示中的 "id xxxx"）
            replace: 替换文字
            force: True=无视迭代窗口限制强制精简更早迭代的结果（跨迭代）

        Returns:
            精简结果说明（成功或错误信息）
        """
        history = self.get_context("history")
        if history is None or not hasattr(history, "compact_by_id"):
            return "错误：compact工具不可用（未获取到消息历史上下文）。"

        compact_id = str(id).strip()
        if not re.fullmatch(r"\d{4}", compact_id):
            return f"错误：id必须为4位数字（收到 '{compact_id}'）。"

        # 布尔归一：模型偶尔以字符串传"true"/"false"，bool("false")为真会误触force
        force = str(force).strip().lower() in ("true", "1", "yes", "on")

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
