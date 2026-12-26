"""事务#3946：report 反复汇报根治回归测试

两个独立缺陷（事务#3995 实例）：
1. ReportTool 门禁绕过：原逻辑优先取模型传入的 progress 参数，模型在 checklist
   真实进度 45% 时自称 progress=100 即可通过门禁 → 第一次 report 未被拒绝。
   修复后：门禁以 DB 中 checklist 的真实 progress 为唯一事实源。
2. flow:complete 推翻 after-hook 裁决：after-hook 对 report 成功返回 block（结束
   事务），但 flow:complete before-hook 随后又 block（progress<100 时要求继续），
   覆盖结束意图 → 模型被迫第二次 report。
   修复后：tool_engine 在 flow:complete 的 metadata 中传递 hook_block 状态，
   ReportHook 检测到后直接放行。
"""

from unittest.mock import MagicMock, patch

import pytest

from peng.hooks.report import ReportHook
from peng.tools.base import DualOutput, REPORT_SUCCESS_SUMMARY
from peng.tools.task import ReportTool

pytestmark = pytest.mark.unit


# ==================== 修复1：report 门禁以 DB 真实进度为准 ====================


def _report_tool_with_task(task_progress: int, unread_info=None):
    """构造 ReportTool，注入 task_manager（DB progress=task_progress）"""
    tool = ReportTool()
    tm = MagicMock()
    tm.get_task.return_value = {
        "id": 3995,
        "progress": task_progress,
        "report": "",
        "content": "",
        "info": "[]",
    }
    tm.db.update_task.return_value = True
    tool._context = {"task_id": 3995, "task_manager": tm}
    return tool, tm


@pytest.fixture(autouse=True)
def _no_daemons_no_unread():
    """绕过 daemon 门禁和未读 info 查询（与本测试焦点无关）"""
    with (
        patch.object(
            ReportTool, "_get_alive_daemons_safe", return_value=[]
        ),
        patch.object(ReportHook, "_get_unread_info", return_value=[]),
    ):
        yield


class TestReportProgressGate:
    async def test_model_claimed_100_but_db_45_rejected(self):
        """模型自称 progress=100 但 DB 真实进度 45% → 必须拒绝（事务#3995 场景）"""
        tool, tm = _report_tool_with_task(task_progress=45)
        result = await tool.execute(summary="工作完成", progress="100")
        assert "❌" in result.summary
        assert "45" in result.summary, "错误信息应显示 DB 真实进度"
        tm.db.update_task.assert_not_called(), "拒绝时不得写入 report 字段"

    async def test_db_100_passes_even_without_progress_param(self):
        """DB 真实进度 100% → 即使模型不传 progress 参数也放行"""
        tool, tm = _report_tool_with_task(task_progress=100)
        result = await tool.execute(summary="工作完成")
        assert REPORT_SUCCESS_SUMMARY in result.summary
        tm.db.update_task.assert_called_once()

    async def test_db_100_passes_with_any_model_progress(self):
        """DB 真实进度 100% → 模型传任意 progress 值均放行（参数不参与门禁）"""
        tool, tm = _report_tool_with_task(task_progress=100)
        result = await tool.execute(summary="工作完成", progress="50")
        assert REPORT_SUCCESS_SUMMARY in result.summary


# ==================== 修复2：flow:complete 不得推翻 after-hook 裁决 ====================


def _history_with_messages(msgs):
    h = MagicMock()
    h._messages = msgs
    h.size.return_value = len(msgs)
    return h


def _report_success_tool_result():
    return {
        "role": "tool",
        "tool_call_id": "call_1",
        "name": "report",
        "content": REPORT_SUCCESS_SUMMARY,
    }


class TestFlowCompleteRespectsAfterHook:
    def test_after_hook_blocked_flow_complete_yields(self):
        """after-hook 已 block（hook_block=True）→ flow:complete 必须放行"""
        hook = ReportHook()
        history = _history_with_messages(
            [
                {"role": "assistant", "content": "完成"},
                _report_success_tool_result(),
                {"role": "user", "content": "🪝  report钩子在工具调用后阻止了流程继续"},
            ]
        )
        # progress=45：修复前 flow:complete 会 block 要求继续 → 反复 report
        metadata = {"history": history, "task": {"progress": 45}, "hook_block": True}
        action, reason = hook.hook_action(1, 3995, "flow", "complete", metadata)
        assert action == "continue", f"after-hook已裁决结束，flow:complete不得推翻: {reason}"

    def test_after_hook_blocked_ignored_for_other_categories(self):
        """hook_block 状态仅影响 flow:complete，不影响其他钩子点"""
        hook = ReportHook()
        history = _history_with_messages([{"role": "user", "content": "hi"}])
        metadata = {"history": history, "task": {"progress": 0}, "hook_block": True}
        action, _ = hook.hook_action(1, 3995, "flow", "prompt", metadata)
        assert action == "continue"

    def test_no_after_hook_block_still_enforces_report(self):
        """无 after-hook block（hook_block=False/缺失）→ flow:complete 维持原门禁"""
        hook = ReportHook()
        history = _history_with_messages(
            [{"role": "user", "content": "开始工作"}, {"role": "assistant", "content": "完成"}]
        )
        metadata = {"history": history, "task": {"progress": 100}}
        action, reason = hook.hook_action(1, 3995, "flow", "complete", metadata)
        assert action == "block", "未 report 仍须强制 report"
        assert "report" in reason


# ==================== 修复3（第一轮 8ba8726）：@endless 不推翻 report 成功 ====================


class TestEndlessNotOverrideReportSuccess:
    def test_endless_task_report_success_completes(self):
        """@endless 事务 report 成功且进度 100 → 直接结束，不再 @endless 二次确认"""
        hook = ReportHook()
        history = _history_with_messages(
            [_report_success_tool_result(), {"role": "assistant", "content": "完成"}]
        )
        metadata = {
            "history": history,
            "task": {"progress": 100, "content": "@endless 持续监控"},
        }
        action, reason = hook.hook_action(1, 3540, "flow", "complete", metadata)
        assert action == "continue", f"@endless 不得推翻已成功的 report: {reason}"
