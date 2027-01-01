"""
测试事务#3090：compact 工具使用情况统计（webui 事务详情页"当前上下文"下方展示）

测试覆盖 peng.cli._task_impl._compact_usage_stats：
1. 成功精简调用：解析 id、精简前/后字符数
2. 失败调用：从调用参数 id（或错误消息 id#xxxx 兜底）解析，标记失败
3. 多模态 content（list 带 text part）的结果消息解析
4. arguments 为非法 JSON / 非 dict 的容错
5. 有调用但结果消息缺失（上下文消息被删）时兜底列出
6. 无 compact 调用时返回空列表
7. 非 compact 工具（如 read）的调用与结果不参与统计
8. 事务#3765：统计项附寻址方式 mode / force；section 按寻址方式分类汇总，不逐条列出使用记录
"""
from __future__ import annotations

# 在导入 peng 模块之前 mock psycopg2 及所有子模块，避免环境依赖
import re
import sys
from unittest.mock import MagicMock

_mock_psycopg2 = MagicMock()
_mock_psycopg2.IntegrityError = type("IntegrityError", (Exception,), {})
sys.modules.setdefault("psycopg2", _mock_psycopg2)
sys.modules.setdefault("psycopg2.extras", MagicMock())
sys.modules.setdefault("psycopg2.pool", MagicMock())
sys.modules.setdefault("psycopg2.errors", MagicMock())
sys.modules.setdefault("asyncpg", MagicMock())

import pytest

from peng.cli._task_impl import _compact_usage_stats


def _assistant_tool_calls(*calls: tuple[str, str, str]) -> dict:
    """构造带 tool_calls 的 assistant 消息

    Args:
        calls: (tool_call_id, 工具名, arguments JSON字符串) 元组序列
    """
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": tcid, "type": "function", "function": {"name": name, "arguments": args}}
            for tcid, name, args in calls
        ],
    }


def _tool_result(tcid: str, name: str, content) -> dict:
    """构造 tool 结果消息"""
    return {"role": "tool", "tool_call_id": tcid, "name": name, "content": content}


class TestCompactUsageStats:
    def test_empty_messages(self):
        """无消息 / 无 compact 调用时返回空列表"""
        assert _compact_usage_stats([]) == []
        assert _compact_usage_stats([{"role": "system", "content": "sys"}]) == []
        assert _compact_usage_stats([{"role": "assistant", "content": "纯文本无tool_calls"}]) == []

    def test_success_call(self):
        """成功精简调用：解析 id 与精简前/后字符数"""
        msgs = [
            _assistant_tool_calls(("call_1", "compact", '{"id": "1001", "replace": "精简后内容"}')),
            _tool_result("call_1", "compact", "已精简：id 1001 对应的工具返回结果，从2728字符精简到227字符。"),
        ]
        stats = _compact_usage_stats(msgs)
        assert stats == [
            {
                "id": "1001",
                "mode": "id",
                "force": False,
                "ok": True,
                "orig": 2728,
                "new": 227,
                "message": "已精简：id 1001 对应的工具返回结果，从2728字符精简到227字符。",
            }
        ]

    def test_success_with_timestamp_prefix(self):
        """带时间戳前缀的成功消息（tool_engine 写入格式）也能解析"""
        msgs = [
            _assistant_tool_calls(("call_1", "compact", '{"id": "1010", "replace": "x"}')),
            _tool_result("call_1", "compact", "[2026-12-07 11:30:07] 已精简：id 1010 对应的工具返回结果，从1363字符精简到342字符。"),
        ]
        stats = _compact_usage_stats(msgs)
        assert stats[0]["ok"] is True
        assert stats[0]["orig"] == 1363
        assert stats[0]["new"] == 342

    def test_clear_thinking_call(self):
        """事务#3679：clear_thinking=true 清空全部历史思考——标识为 clear_thinking，orig=清空字符数、new=0；
        历史已无思考的空操作计为成功（noop，0 字符）"""
        ok_msg = (
            "已清空全部历史思考内容：2 条 assistant 消息的 reasoning_content，从600字符清空到0字符。"
            "精简后上下文约 146K tokens（压缩阈值 312K 的 46%），已低于压缩阈值的 60%，提醒标记已清除（再次紧张会再次提醒）。"
        )
        noop_msg = "历史中无需清空的思考内容（assistant 消息均无 reasoning_content 或已清空）。"
        msgs = [
            _assistant_tool_calls(("call_1", "compact", '{"clear_thinking": true}')),
            _tool_result("call_1", "compact", "[2026-12-22 11:30:07] " + ok_msg),
            _assistant_tool_calls(("call_2", "compact", '{"clear_thinking": "true", "id": "1234"}')),
            _tool_result("call_2", "compact", noop_msg),
        ]
        stats = _compact_usage_stats(msgs)
        clr = {"mode": "clear_thinking", "force": False, "ok": True, "new": 0}
        assert stats[0] == {"id": "clear_thinking", "orig": 600, "message": "[2026-12-22 11:30:07] " + ok_msg, **clr}
        assert stats[1] == {"id": "clear_thinking", "orig": 0, "message": noop_msg, "noop": True, **clr}

    def test_clear_thinking_call_with_anchor(self):
        """事务#4025（风主#17568）：clear_thinking 保留思考锚点（事务#3938）后的两种成功文案均须计为成功——
        ① 现行文案"从N字符清空到M字符（保留最近 K 条/M字符作为思考模式锚点）"：orig=N、new=M（剩余锚点字符）；
        ② 事务#3938~#4024 期间落库的旧文案"从N字符清空（保留最近 K 条/M字符…）。"（缺"到M字符"段）：
           orig=N、new=0。此前 ② 不匹配 _COMPACT_OK_CLEAR_RE → 详情页把成功的 clear_thinking 误判为失败。"""
        new_msg = (
            "已清空全部历史思考内容：134 条 assistant 消息的 reasoning_content，"
            "从503301字符清空到583字符（保留最近 5 条/583字符作为思考模式锚点）。"
            "精简后上下文约 83K tokens（压缩阈值 312K 的 26%），已低于压缩阈值的 60%，提醒标记已清除（再次紧张会再次提醒）。"
        )
        legacy_msg = (
            "已清空全部历史思考内容：134 条 assistant 消息的 reasoning_content，"
            "从503301字符清空（保留最近 5 条/583字符作为思考模式锚点）。"
            "精简后上下文约 83K tokens（压缩阈值 312K 的 26%），已低于压缩阈值的 60%，提醒标记已清除（再次紧张会再次提醒）。"
        )
        msgs = [
            _assistant_tool_calls(("call_1", "compact", '{"clear_thinking": true}')),
            _tool_result("call_1", "compact", "[2026-12-27 14:14:57] " + new_msg),
            _assistant_tool_calls(("call_2", "compact", '{"clear_thinking": true}')),
            _tool_result("call_2", "compact", "[2026-12-27 14:14:57] " + legacy_msg),
        ]
        stats = _compact_usage_stats(msgs)
        common = {"id": "clear_thinking", "mode": "clear_thinking", "force": False, "ok": True}
        assert stats[0] == {**common, "orig": 503301, "new": 583, "message": "[2026-12-27 14:14:57] " + new_msg}
        assert stats[1] == {**common, "orig": 503301, "new": 0, "message": "[2026-12-27 14:14:57] " + legacy_msg}
        # 分类汇总：clear_thinking 2 次调用、2 次成功、0 次失败
        from peng.cli._task_impl import _compact_stats_section_html

        html = _compact_stats_section_html(stats)
        assert re.search(r"clear_thinking 清空历史思考</th><td[^>]*>2</td><td[^>]*>2</td><td[^>]*>0</td>", html)

    def test_section_html_categorized_summary(self):
        """事务#3765（风主#17387）：统计 section 不逐条列出使用记录，按寻址方式分类汇总 + 失败原因汇总"""
        from peng.cli._task_impl import _compact_stats_section_html

        ok_msg = "已精简：id 1001 对应的工具返回结果，从2728字符精简到227字符。"
        ok_force_msg = (
            "已精简：id 1002 对应的工具返回结果，从1000字符精简到10字符"
            "（force强制精简：位于1次迭代窗口之外（偏移2次迭代），该位置之后的上下文前缀缓存已失效）。"
        )
        err = "错误：id#1000 对应的工具结果不在最近3次迭代精简窗口内（消息#3），禁止跨迭代清理。"
        ts_ok_msg = "已精简：[2026-12-22 10:00:01] thinking消息（消息#1），从1520字符精简到35字符。"
        ts_err_msg = "错误：未找到时间戳 [2026-12-22 10:00:20] 开头的output消息。"
        clear_msg = "已清空全部历史思考内容：130 条 assistant 消息的 reasoning_content，从464323字符清空到0字符。"
        noop_msg = "历史中无需清空的思考内容（assistant 消息均无 reasoning_content 或已清空）。"
        stats = _compact_usage_stats(
            [
                _assistant_tool_calls(("c1", "compact", '{"id": "1001", "replace": "x"}')),
                _tool_result("c1", "compact", ok_msg),
                _assistant_tool_calls(("c2", "compact", '{"id": "1000", "replace": "x"}')),
                _tool_result("c2", "compact", err),
                _assistant_tool_calls(("c3", "compact", '{"clear_thinking": true}')),
                _tool_result("c3", "compact", clear_msg),
                _assistant_tool_calls(("c4", "compact", '{"clear_thinking": true}')),
                _tool_result("c4", "compact", noop_msg),
                _assistant_tool_calls(("c5", "compact", '{"id": "1002", "replace": "x", "force": true}')),
                _tool_result("c5", "compact", ok_force_msg),
                _assistant_tool_calls(("c6", "compact", '{"ts": "2026-12-22 10:00:01", "part": "thinking", "replace": "x"}')),
                _tool_result("c6", "compact", ts_ok_msg),
                _assistant_tool_calls(("c7", "compact", '{"ts": "2026-12-22 10:00:20", "part": "output", "replace": "x"}')),
                _tool_result("c7", "compact", ts_err_msg),
                _assistant_tool_calls(("c8", "compact", "bad json")),  # 结果缺失 + 参数缺失
            ]
        )
        assert [(s["mode"], s["ok"], s["force"]) for s in stats] == [
            ("id", True, False),
            ("id", False, False),
            ("clear_thinking", True, False),
            ("clear_thinking", True, False),
            ("id", True, True),
            ("ts", True, False),
            ("ts", False, False),
            ("", False, False),
        ]
        html = _compact_stats_section_html(stats)
        # 标题总计：成功 5（id 2 + ts 1 + clear 2），字符累计 2728+1000+1520+464323 → 227+10+35+0
        assert "共8次调用：成功5次，失败3次" in html
        assert "累计从469,571字符精简到272字符，节省469,299字符" in html
        assert "其中 clear_thinking 2 次" in html
        # 不逐条列出：无记录行、无返回消息 title、无目标 code、无逐条表标题
        assert "<code>" not in html and 'title="' not in html
        assert "精简记录" not in html and "清空历史思考记录" not in html
        # 分类汇总表在前，失败原因汇总在后
        i_sum = html.index("分类汇总")
        i_fail = html.index("失败原因汇总")
        assert i_sum < i_fail
        tbl = html[i_sum:i_fail]
        labels = ["按 id 寻址（工具结果）", "按 ts+part 寻址（任意消息）", "clear_thinking 清空历史思考", "参数缺失/未识别"]
        pos = [tbl.index(label) for label in labels]
        assert pos == sorted(pos)
        NC = '<td style="text-align:right;white-space:nowrap">'
        assert f'<tr><th>按 id 寻址（工具结果）</th>{NC}3</td>{NC}2（force 强制 1 次）</td>{NC}1</td>{NC}3,728</td>{NC}237</td>{NC}3,491</td></tr>' in tbl
        assert f'<tr><th>按 ts+part 寻址（任意消息）</th>{NC}2</td>{NC}1</td>{NC}1</td>{NC}1,520</td>{NC}35</td>{NC}1,485</td></tr>' in tbl
        assert f'<tr><th>clear_thinking 清空历史思考</th>{NC}2</td>{NC}2（无需清空 1 次）</td>{NC}0</td>{NC}464,323</td>{NC}0</td>{NC}464,323</td></tr>' in tbl
        assert f'<tr><th>参数缺失/未识别</th>{NC}1</td>{NC}0</td>{NC}1</td>{NC}-</td>{NC}-</td>{NC}-</td></tr>' in tbl
        assert f'<tr><th>合计</th>{NC}8</td>{NC}5</td>{NC}3</td>{NC}469,571</td>{NC}272</td>{NC}469,299</td></tr>' in tbl
        fail_tbl = html[i_fail:]
        assert "<tr><th>超出迭代窗口</th><td>1次</td>" in fail_tbl
        assert "<tr><th>ts未找到</th><td>1次</td>" in fail_tbl
        assert "<tr><th>结果缺失</th><td>1次</td>" in fail_tbl
        # 失败原因文案中的尖括号被转义（_h 为文本节点转义，引号无需转义；现无属性列故不再有 title）
        html_x = _compact_stats_section_html(
            [
                {
                    "id": 'a"<b>',
                    "mode": "",
                    "force": False,
                    "ok": False,
                    "orig": 0,
                    "new": 0,
                    "message": 'x"<y>',
                    "reason": '其他失败"<r>',
                    "offset": 0,
                    "chars": 0,
                }
            ]
        )
        assert "<th>其他失败\"&lt;r&gt;</th>" in html_x
        assert "a\"" not in html_x and "<b>" not in html_x  # id/返回消息不再出现在页面中
        assert "共1次调用：成功0次，失败1次" in html_x and "累计从" not in html_x

    def test_mode_inferred_from_error_text(self):
        """事务#3765：参数缺失时按错误文案兜底判定寻址方式（id#xxxx → id；未找到时间戳 → ts）"""
        msgs = [
            _assistant_tool_calls(("c1", "compact", '{"replace": "x"}')),
            _tool_result("c1", "compact", "错误：id#1234 未找到。"),
            _assistant_tool_calls(("c2", "compact", "bad json")),
            _tool_result("c2", "compact", "错误：未找到时间戳 [2026-12-22 10:00:20] 开头的output消息。"),
        ]
        stats = _compact_usage_stats(msgs)
        assert stats[0]["mode"] == "id" and stats[0]["id"] == "1234" and stats[0]["reason"] == "id未找到"
        assert stats[1]["mode"] == "ts" and stats[1]["id"] == "" and stats[1]["reason"] == "ts未找到"


    def test_failed_call_id_from_arguments(self):
        """失败调用：id 取自调用参数（优先于错误消息文本）"""
        err = "错误：id#1000 对应的工具结果不在最近3次迭代精简窗口内（消息#3），禁止跨迭代清理。"
        msgs = [
            _assistant_tool_calls(("call_1", "compact", '{"id": "1000", "replace": "yy"}')),
            _tool_result("call_1", "compact", err),
        ]
        stats = _compact_usage_stats(msgs)
        # 🔧 事务#3214：失败项附带 reason/offset/chars；🔧 事务#3765：附 mode/force
        assert stats == [
            {
                "id": "1000",
                "mode": "id",
                "force": False,
                "ok": False,
                "orig": 0,
                "new": 0,
                "message": err,
                "reason": "超出迭代窗口",
                "offset": 0,
                "chars": 0,
            }
        ]

    def test_failed_call_id_from_error_text(self):
        """失败调用：参数无 id 时从错误消息 id#xxxx 兜底提取"""
        msgs = [
            _assistant_tool_calls(("call_1", "compact", '{"replace": "yy"}')),
            _tool_result("call_1", "compact", "错误：id#1234 未找到。"),
        ]
        stats = _compact_usage_stats(msgs)
        assert stats[0]["id"] == "1234"
        assert stats[0]["ok"] is False
        assert stats[0]["mode"] == "id"  # 事务#3765：由错误文案 id#xxxx 兜底判定寻址方式

    def test_multimodal_content(self):
        """多模态 content（list 带 text part）的结果消息解析"""
        msgs = [
            _assistant_tool_calls(("call_1", "compact", '{"id": "1012", "replace": ""}')),
            _tool_result(
                "call_1",
                "compact",
                [{"type": "text", "text": "已精简：id 1012 对应的工具返回结果，从1119字符精简到185字符。"}],
            ),
        ]
        stats = _compact_usage_stats(msgs)
        assert stats[0] == {
            "id": "1012",
            "mode": "id",
            "force": False,
            "ok": True,
            "orig": 1119,
            "new": 185,
            "message": "已精简：id 1012 对应的工具返回结果，从1119字符精简到185字符。",
        }

    def test_non_compact_tools_ignored(self):
        """非 compact 工具（read 等）的调用与结果不参与统计"""
        msgs = [
            _assistant_tool_calls(
                ("call_1", "read", '{"filePath": "/x"}'),
                ("call_2", "compact", '{"id": "1001", "replace": "x"}'),
            ),
            _tool_result("call_1", "read", "已精简：id 9999 对应的工具返回结果，从100字符精简到10字符。"),
            _tool_result("call_2", "compact", "已精简：id 1001 对应的工具返回结果，从2728字符精简到227字符。"),
        ]
        stats = _compact_usage_stats(msgs)
        assert len(stats) == 1
        assert stats[0]["id"] == "1001"

    def test_missing_result_message(self):
        """有调用但结果消息缺失（上下文被删）时兜底列出，message 为空"""
        msgs = [
            _assistant_tool_calls(("call_5", "compact", '{"id": "1042", "replace": "x"}')),
        ]
        stats = _compact_usage_stats(msgs)
        assert stats == [
            {
                "id": "1042",
                "mode": "id",
                "force": False,
                "ok": False,
                "orig": 0,
                "new": 0,
                "message": "",
                "reason": "结果缺失",
                "offset": 0,
                "chars": 0,
            }
        ]

    def test_bad_arguments_json(self):
        """arguments 为非法 JSON 时容错：id 为空串、寻址方式未知，不抛异常"""
        msgs = [
            _assistant_tool_calls(("call_1", "compact", "bad json")),
        ]
        stats = _compact_usage_stats(msgs)
        assert stats == [
            {
                "id": "",
                "mode": "",
                "force": False,
                "ok": False,
                "orig": 0,
                "new": 0,
                "message": "",
                "reason": "结果缺失",
                "offset": 0,
                "chars": 0,
            }
        ]

    def test_order_follows_message_flow(self):
        """统计顺序跟随消息流（结果消息顺序）"""
        msgs = [
            _assistant_tool_calls(
                ("call_1", "compact", '{"id": "1001", "replace": "x"}'),
                ("call_2", "compact", '{"id": "1002", "replace": "y"}'),
            ),
            _tool_result("call_2", "compact", "已精简：id 1002 对应的工具返回结果，从10字符精简到5字符。"),
            _tool_result("call_1", "compact", "已精简：id 1001 对应的工具返回结果，从2728字符精简到227字符。"),
        ]
        stats = _compact_usage_stats(msgs)
        assert [s["id"] for s in stats] == ["1002", "1001"]

    def test_mixed_realistic_flow(self):
        """混合真实场景：成功+失败+缺失兜底+无关工具"""
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "任务"},
            _assistant_tool_calls(
                ("call_1", "compact", '{"id": "1001", "replace": "内容精简：xx"}'),
                ("call_2", "compact", '{"id": "1000", "replace": "无用信息"}'),
                ("call_3", "read", '{"filePath": "/a"}'),
            ),
            _tool_result("call_3", "read", "文件内容..."),
            _tool_result("call_1", "compact", "已精简：id 1001 对应的工具返回结果，从2728字符精简到227字符。"),
            _tool_result(
                "call_2",
                "compact",
                "错误：id#1000 对应的工具结果不在最近3次迭代精简窗口内（消息#3），禁止跨迭代清理。",
            ),
            _assistant_tool_calls(("call_4", "compact", '{"id": "1042", "replace": "x"}')),
        ]
        stats = _compact_usage_stats(msgs)
        assert len(stats) == 3
        assert stats[0]["ok"] is True and stats[0]["orig"] == 2728
        assert stats[1]["ok"] is False and stats[1]["id"] == "1000"
        assert stats[2]["ok"] is False and stats[2]["id"] == "1042" and stats[2]["mode"] == "id"
        assert stats[2]["reason"] == "结果缺失" and stats[2]["message"] == ""

    def test_force_cross_iteration_message_contract(self, monkeypatch):
        """事务#3653：compact_by_id(force=True) 真实产出的消息与统计解析契约兼容

        - 窗口拒绝消息（追加force提示后）仍分类为"超出迭代窗口"，offset/chars正确
        - force跨迭代成功消息（追加说明后）仍按成功解析，orig/new字符数正确
        """
        from peng.llm.tool_engine import MessageHistory

        monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
        # 🔧 事务#4368：关闭"总迭代数<16不限制远迭代"放宽（本用例复现窗口拒绝，需成熟历史语义）
        monkeypatch.setattr(MessageHistory, "_compact_window_unlimited", lambda self: False)
        h = MessageHistory()
        h.add_user("任务")
        h.mark_iteration_start()  # 迭代1（目标所在，N=1时在窗口外）
        h.add_assistant(
            "",
            tool_calls=[{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
        )
        hint = "\n 请用compact工具清理或精简，id 1234，尽量节省上下文空间！"
        body = "[ts] 过时结论 " + "x" * 2000
        h.add_tool_result("c1", "bash", body + hint, add_timestamp=False)
        h.mark_iteration_start()  # 迭代2
        h.add_tool_result("c2", "compact", "已精简", add_timestamp=False)
        h.mark_iteration_start()  # 迭代3（当前）
        ok, rejected = h.compact_by_id("1234", "摘要")
        assert ok is False and "force=true" in rejected
        ok2, forced_ok = h.compact_by_id("1234", "摘要", force=True)
        assert ok2 is True and "force强制精简" in forced_ok
        orig_len = len(body) + len(hint)

        msgs = [
            _assistant_tool_calls(("call_1", "compact", '{"id": "1234", "replace": "摘要"}')),
            _tool_result("call_1", "compact", rejected),
            _assistant_tool_calls(("call_2", "compact", '{"id": "1234", "replace": "摘要", "force": true}')),
            _tool_result("call_2", "compact", forced_ok),
        ]
        stats = _compact_usage_stats(msgs)
        assert len(stats) == 2
        assert stats[0]["ok"] is False and stats[0]["reason"] == "超出迭代窗口"
        assert stats[0]["offset"] == 2 and stats[0]["chars"] == orig_len
        assert stats[0]["force"] is False and stats[0]["mode"] == "id"
        assert stats[1]["ok"] is True and stats[1]["orig"] == orig_len and stats[1]["new"] == 2
        assert stats[1]["force"] is True  # 事务#3765：force 强制精简调用被识别


    def test_ts_mode_success_parse_and_args_id(self):
        """事务#3653：ts+part 寻址的成功消息按成功解析（id 字段=ts），失败项 id 取调用参数 ts"""
        ok_msg = (
            "已精简：[2026-12-22 10:00:01] thinking消息（消息#1），从1520字符精简到35字符"
            "（force强制精简：位于1次迭代窗口之外（偏移2次迭代），该位置之后的上下文前缀缓存已失效）。"
        )
        err_msg = (
            "错误：未找到时间戳 [2026-12-22 10:00:20] 开头的output消息。"
            "请核对消息开头的时间戳（精确到秒或分钟）与 part（user/thinking/output/tool）；"
            "无时间戳的旧消息不能按ts精简，工具结果请用 id 寻址。"
        )
        msgs = [
            _assistant_tool_calls(
                ("call_1", "compact", '{"ts": "2026-12-22 10:00:01", "part": "thinking", "replace": "x", "force": true}')
            ),
            _tool_result("call_1", "compact", ok_msg),
            _assistant_tool_calls(("call_2", "compact", '{"ts": "2026-12-22 10:00:20", "part": "output", "replace": "x"}')),
            _tool_result("call_2", "compact", err_msg),
        ]
        stats = _compact_usage_stats(msgs)
        assert stats[0] == {
            "id": "2026-12-22 10:00:01",
            "mode": "ts",
            "force": True,
            "ok": True,
            "orig": 1520,
            "new": 35,
            "message": ok_msg,
        }
        assert stats[1]["ok"] is False and stats[1]["id"] == "2026-12-22 10:00:20" and stats[1]["mode"] == "ts"
        # 🔧 事务#3765：ts 寻址的未找到错误归类为 ts未找到（原误归 id未找到）
        assert stats[1]["reason"] == "ts未找到"

