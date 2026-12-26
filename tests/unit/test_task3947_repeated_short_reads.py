"""事务#3947：同一文件反复短读取检测单元测试

覆盖：
- _extract_read_calls 兼容对象式/字典式工具调用，仅提取 read 且带 filePath 的调用
- _check_repeated_short_reads 对「同文件多次短读取」命中并注入提示
- 整文件读取（limit 缺省或 >=300）不提示
- 不同文件交替读取不提示
- 命中后窗口清空，不会连续重复警告
- 建议行数来自配置 read_loop_hint_lines（默认与 ReadTool 默认 limit 2000 一致）
- 一次读 2000 行不属于短读取
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from peng.llm import tool_engine as te
from peng.llm.tool_engine import ToolExecutionEngine
from peng.config.loader import LLMPromptsConfig


def _make_engine() -> ToolExecutionEngine:
    engine = ToolExecutionEngine.__new__(ToolExecutionEngine)
    # _prompts 是动态读取 config 的 property，测试中 patch load_config
    cfg = MagicMock()
    cfg.llm.prompts = LLMPromptsConfig()
    p = patch.object(te, "load_config", return_value=cfg)
    p.start()
    _PATCHERS.append(p)
    engine._save_history = MagicMock()
    engine._read_calls = []
    return engine


@pytest.fixture
def output_manager(monkeypatch):
    """引擎通过模块级 get_output_manager() 写终端回显（非引擎自身方法），
    mock 之以断言提示是否写入输出。"""
    stub = MagicMock()
    monkeypatch.setattr(te, "get_output_manager", lambda: stub)
    return stub


_PATCHERS: list = []


@pytest.fixture(autouse=True)
def _stop_patches():
    yield
    while _PATCHERS:
        _PATCHERS.pop().stop()


def _obj_read(path: str, offset=1, limit=60) -> SimpleNamespace:
    return SimpleNamespace(
        name="read",
        arguments={"filePath": path, "offset": offset, "limit": limit},
    )


def _dict_read(path: str, offset=1, limit=60) -> dict:
    return {
        "function": {
            "name": "read",
            "arguments": json.dumps(
                {"filePath": path, "offset": offset, "limit": limit}
            ),
        }
    }


@pytest.mark.parametrize("factory", [_obj_read, _dict_read], ids=["obj", "dict"])
def test_extract_read_calls_both_formats(factory):
    calls = [
        factory("/a.py", offset=10, limit=30),
        SimpleNamespace(name="grep", arguments={"pattern": "x"}),
        {"function": {"name": "edit", "arguments": "{}"}},
    ]
    reads = ToolExecutionEngine._extract_read_calls(calls)
    assert reads == [("read", {"filePath": "/a.py", "offset": 10, "limit": 30})]


def test_extract_ignores_read_without_filepath():
    calls = [SimpleNamespace(name="read", arguments={"offset": 1})]
    assert ToolExecutionEngine._extract_read_calls(calls) == []


def test_same_file_short_reads_triggers_hint(output_manager):
    engine = _make_engine()
    history = MagicMock()
    for off in range(1, 6):
        hit = engine._check_repeated_short_reads([_obj_read("/big.py", off)], history, 1)
    assert hit is True
    history.add_user.assert_called_once()
    hint = history.add_user.call_args[0][0]
    # 提示中的读取行数来自配置 read_loop_hint_lines（默认与 ReadTool 默认 limit 一致），非硬编码
    from peng.tools.file import DEFAULT_READ_LIMIT

    assert str(DEFAULT_READ_LIMIT) in hint
    assert "{read_limit}" not in hint, "占位符未被替换"
    assert "compact" in hint
    output_manager.write_output.assert_called_once()
    assert output_manager.write_output.call_args.kwargs["source"] == "system"


def test_full_file_reads_do_not_trigger():
    engine = _make_engine()
    history = MagicMock()
    for _ in range(8):
        hit = engine._check_repeated_short_reads(
            [_obj_read("/a.py", limit=2000)], history, 1
        )
    assert hit is False
    history.add_user.assert_not_called()


def test_default_limit_counts_as_not_short():
    engine = _make_engine()
    history = MagicMock()
    call = SimpleNamespace(name="read", arguments={"filePath": "/a.py"})
    for _ in range(8):
        hit = engine._check_repeated_short_reads([call], history, 1)
    assert hit is False


def test_full_default_limit_is_not_short():
    engine = _make_engine()
    history = MagicMock()
    for _ in range(8):
        hit = engine._check_repeated_short_reads(
            [_obj_read("/a.py", limit=2000)], history, 1
        )
    assert hit is False


def test_hint_lines_configurable():
    """read_loop_hint_lines 在 peng.json 中可配置，占位符按配置值替换"""
    cfg = MagicMock()
    cfg.llm.prompts = LLMPromptsConfig(read_loop_hint_lines=500)
    p = patch.object(te, "load_config", return_value=cfg)
    p.start()
    _PATCHERS.append(p)
    engine = ToolExecutionEngine.__new__(ToolExecutionEngine)
    engine._save_history = MagicMock()
    engine._read_calls = []
    history = MagicMock()
    for off in range(1, 6):
        engine._check_repeated_short_reads([_obj_read("/a.py", off)], history, 1)
    hint = history.add_user.call_args[0][0]
    assert "500" in hint and "2000" not in hint


def test_hint_text_loaded_from_config():
    prompts = LLMPromptsConfig()
    assert "{read_limit}" in prompts.read_loop_hint
    assert "compact" in prompts.read_loop_hint
    # 默认值必须与 ReadTool 默认 limit 一致
    from peng.tools.file import DEFAULT_READ_LIMIT

    assert prompts.read_loop_hint_lines == DEFAULT_READ_LIMIT


def test_different_files_do_not_trigger():
    engine = _make_engine()
    history = MagicMock()
    for i in range(8):
        hit = engine._check_repeated_short_reads(
            [_obj_read(f"/f{i}.py")], history, 1
        )
    assert hit is False


def test_window_is_bounded():
    engine = _make_engine()
    history = MagicMock()
    for i in range(20):
        engine._check_repeated_short_reads([_obj_read(f"/f{i % 3}.py")], history, 1)
    assert len(engine._read_calls) == ToolExecutionEngine.READ_LOOP_WINDOW


def test_window_reset_after_hit():
    engine = _make_engine()
    history = MagicMock()
    for off in range(1, 6):
        engine._check_repeated_short_reads([_obj_read("/big.py", off)], history, 1)
    assert engine._read_calls == []
    # 命中后再读 1 次不应再次警告
    hit = engine._check_repeated_short_reads([_obj_read("/big.py", 99)], history, 1)
    assert hit is False


def test_parallel_reads_in_one_round_counted():
    engine = _make_engine()
    history = MagicMock()
    calls = [_obj_read("/big.py", off) for off in (1, 101, 201)]
    hit = engine._check_repeated_short_reads(calls, history, 1)
    assert hit is False
    hit = engine._check_repeated_short_reads(calls[:2], history, 1)
    assert hit is True
