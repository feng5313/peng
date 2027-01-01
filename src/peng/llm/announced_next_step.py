"""事务#4482（refine1 §2.4-1）：宣布下一步检测纯函数。

alma announced-next-step.ts 移植：回合最后一步**宣布要做某事却无工具调用就停止**
（"好的，我来看一下。"/冒号结尾"同时我先排查…："），用户被迫反复输入"继续"。
条件性提议（"如果需要，我来改"）或收尾语（"我先到这"）视为回答非宣布。

纯函数设计：_announced_next_step(text) 只做文本判定，无副作用、无状态，
连续次数上限（MAX_ANNOUNCED_CONTINUES）由引擎侧跟踪（见 tool_engine 集成点）。
"""

from __future__ import annotations

import re

# 🔧 事务#4482：连续命中上限（防无限续跑），可由 llm.max_announced_continues 配置覆盖
MAX_ANNOUNCED_CONTINUES = 4

# 中文宣布标记 + 动作词
_ZH_MARKERS = r"(?:我这就|让我|我来|马上|立刻|现在|先来|开始|继续|正在|稍等)"
_ZH_ACTIONS = (
    r"(?:检查|查看|看一下|看看|运行|执行|修复|修改|更新|读取|搜索|测试|写入|创建|删除|"
    r"分析|处理|实现|调整|优化|排查|定位|确认|验证|获取|查询|打开|启动|停止|编译|构建|"
    r"部署|提交|推送|拉取|同步|备份|恢复|重置|清空|清理|统计|计算|比较|对比|总结|记录|"
    r"汇报|报告|通知|提醒|注入|加载|卸载|安装|配置|设置|启用|禁用|调试|追踪|跟踪|监控|"
    r"观察|等待|轮询|重试|回滚|撤销|完成|收尾|落地)"
)
# 英文宣布标记 + 动作词
_EN_MARKERS = r"(?:let me|let's|i'll|i will|i'm going to|going to)"
_EN_ACTIONS = (
    r"(?:check|look|run|start|fix|update|read|search|test|write|create|delete|"
    r"analyz|analys|process|implement|adjust|optimiz|optimis|verify|confirm|fetch|"
    r"query|open|close|stop|compile|build|deploy|commit|push|pull|sync|backup|"
    r"restore|reset|clear|clean|count|compar|summariz|summaris|record|report|notify|"
    r"remind|inject|load|unload|install|configur|enable|disable|debug|trace|monitor|"
    r"observ|wait|poll|retry|rollback|revert|complet|finish)"
)

# 宣布行动正则：标记 + 动作词（中英文，标记与动作之间允许少量非动作字符）
_ANNOUNCE_RE = re.compile(
    _ZH_MARKERS
    + r"[^。！？\n]{0,12}?"
    + _ZH_ACTIONS
    + r"|"
    + _EN_MARKERS
    + r"[^.\n]{0,20}?"
    + _EN_ACTIONS,
    re.IGNORECASE,
)

# 条件性提议排除（"如果需要，我来改"不是宣布）
_CONDITIONAL_RE = re.compile(
    r"如果|要是|的话|是否|要不要|假如|倘若|万一|"
    r"\bif\b|\bwhether\b|\bwould you\b|\bshould i\b|\bwant me\b|\bdo you want\b",
    re.IGNORECASE,
)

# 收尾语排除（"我先到这"不是宣布）
_SIGN_OFF_RE = re.compile(
    r"先到这|先这样|先停|盯着|关注|留意|等你|等您|让我知道|到此为止|就到这里|再见|"
    r"\bgoodbye\b|\bsee you\b|\btalk later\b|\bsign off\b|\bthat's all\b|"
    r"\bthat is all\b|\bdone for now\b|\bi'm done\b|\biam done\b",
    re.IGNORECASE,
)

# 子句分隔（取最后子句判定）
_CLAUSE_SPLIT_RE = re.compile(r"[。！？；\n]")


def _last_clause(text: str) -> str:
    """取最后一个非空子句（按。！？；换行切分）"""
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c.strip()]
    return clauses[-1] if clauses else text.strip()


def _announced_next_step(text: str) -> bool:
    """判定文本是否"宣布下一步却未执行"。

    命中条件（满足其一）：
    1. 冒号结尾（：/:）——"同时我先排查…："暗示后面有动作
    2. 最后子句匹配"宣布行动"正则（中文标记+动作词 / 英文标记+动作词）

    排除（优先级高于命中）：
    - 条件性提议（如果/要是/的话/是否/要不要/if/whether/would you/should I/want me）
    - 收尾语（先到这/先这样/先停/盯着/关注/留意/等你/等您/让我知道/goodbye/that's all…）

    Args:
        text: 回合最终文本（无 tool_call 的 assistant 输出）

    Returns:
        True 表示命中"宣布下一步"，应注入 nudge 续跑
    """
    if not text or not text.strip():
        return False
    stripped = text.strip()

    # 排除：收尾语（最高优先级——"我先到这"即使含动作词也不算宣布）
    if _SIGN_OFF_RE.search(stripped):
        return False

    # 排除：条件性提议
    if _CONDITIONAL_RE.search(stripped):
        return False

    # 命中：冒号结尾
    if stripped.endswith("：") or stripped.endswith(":"):
        return True

    # 命中：最后子句匹配宣布行动正则
    last = _last_clause(stripped)
    if _ANNOUNCE_RE.search(last):
        return True

    return False
