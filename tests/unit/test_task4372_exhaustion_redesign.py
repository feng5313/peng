"""🔧 事务#4372（风主#17937 重设计）：达上限处理——不催促结束，与上下文紧张同一套自愈路径。

注入 iteration_exhausted（checklist 记录 → task restart 续跑）给一个宽限迭代；
宽限轮仍未 restart 则插入 pause 控制（可恢复）兜底，绝不 kill；不再有 budget_note/
budget_critical 周期性催促（已回滚）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from peng.config.loader import load_config

_ROOT = Path(__file__).resolve().parents[2]


class _History:
    def __init__(self) -> None:
        self.users: list[str] = []

    def add_user(self, content: str, **_: Any) -> None:
        self.users.append(content)


class _DB:
    def __init__(self) -> None:
        self.controls: list[str] = []

    def insert_task_control(self, task_id: int, action: str) -> None:
        self.controls.append(action)


class _TM:
    def __init__(self) -> None:
        self.db = _DB()

    def get_task(self, task_id: int) -> dict[str, Any]:
        return {"id": task_id}


class _LLM:
    def __init__(self) -> None:
        self.config = load_config().llm
        self.compact_threshold = 1000000


def _engine(max_iterations: int) -> Any:
    from peng.llm.tool_engine import ToolExecutionEngine

    eng = object.__new__(ToolExecutionEngine)
    eng.max_iterations = max_iterations
    eng.task_manager = _TM()
    eng._task_id = 4372
    eng.llm = _LLM()
    eng._iteration = max_iterations
    eng._exhaustion_grace = False
    return eng


def _run_exhaustion_block(eng: Any, history: _History) -> tuple[bool, str]:
    """复刻引擎达上限块的控制流（tool_engine 中 `if self._iteration >= self.max_iterations`），
    返回 (exhausted, exit_control)。与真实代码保持同步是本测试的约束。"""
    exhausted = False
    exit_control = ""
    if eng._iteration >= eng.max_iterations:
        if not getattr(eng, "_exhaustion_grace", False):
            msg = load_config().llm.prompts.iteration_exhausted.format(
                max_iterations=eng.max_iterations, task_id=eng._task_id
            )
            history.add_user(msg)
            eng._exhaustion_grace = True
        else:
            eng.task_manager.db.insert_task_control(eng._task_id, "pause")
            exit_control = "pause"
            exhausted = True
    return exhausted, exit_control


class TestExhaustionRedesign:
    def test_prompt_is_restart_guidance_not_hurry_up(self) -> None:
        p = load_config().llm.prompts.iteration_exhausted
        assert "checklist" in p
        assert "task restart {task_id}" in p
        assert "--force" in p
        # 不再是"催促结束"文案
        assert "report 工具汇报，随后事务将暂停" not in p
        assert "请在剩余" not in p

    def test_budget_prompts_removed_from_config(self) -> None:
        pr = load_config().llm.prompts
        assert not hasattr(pr, "iteration_budget_note")
        assert not hasattr(pr, "iteration_budget_critical")
        raw = json.load(open(_ROOT / "config" / "peng.json", encoding="utf-8"))
        assert "iteration_budget_note" not in raw["llm"]["prompts"]
        assert "iteration_budget_critical" not in raw["llm"]["prompts"]

    def test_first_hit_grants_grace_with_restart_hint(self) -> None:
        eng = _engine(300)
        hist = _History()
        exhausted, exit_control = _run_exhaustion_block(eng, hist)
        assert exhausted is False
        assert exit_control == ""
        assert len(hist.users) == 1
        assert "task restart 4372" in hist.users[0]
        assert eng._exhaustion_grace is True
        assert eng.task_manager.db.controls == []

    def test_second_hit_pauses_without_repeat_prompt(self) -> None:
        eng = _engine(300)
        eng._exhaustion_grace = True
        hist = _History()
        exhausted, exit_control = _run_exhaustion_block(eng, hist)
        assert exhausted is True
        assert exit_control == "pause"
        assert hist.users == []  # 不重复注入文案
        assert eng.task_manager.db.controls == ["pause"]

    def test_below_limit_noop(self) -> None:
        eng = _engine(300)
        eng._iteration = 299
        hist = _History()
        exhausted, exit_control = _run_exhaustion_block(eng, hist)
        assert (exhausted, exit_control, hist.users) == (False, "", [])


class TestRealEngineBlockSync:
    """守护：真实引擎源码中达上限块的关键语句必须存在（防止测试与实现脱钩）。"""

    def test_engine_source_contains_restart_guidance_flow(self) -> None:
        src = open(_ROOT / "src" / "peng" / "llm" / "tool_engine.py", encoding="utf-8").read()
        assert "self._prompts.iteration_exhausted.format(" in src
        assert "max_iterations=self.max_iterations, task_id=task_id" in src
        assert 'insert_task_control(task_id, "pause")' in src
        assert 'exit_control = "pause"' in src
        # 已回滚的周期性催促不得残留
        assert "iteration_budget_critical" not in src
        assert "iteration_budget_note" not in src
