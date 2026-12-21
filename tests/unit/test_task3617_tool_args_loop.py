#!/usr/bin/env python3
"""事务#3617：工具参数流复读检测（事务#3612漏检根因修复）

漏检现场：模型生成 bash 工具的 purpose 参数时退化复读，157KB/175KB 垃圾（第二次持续
122秒）流式输出期间引擎完全不可见——client 只在 finish_reason 时整包 yield tool_calls，
_StreamContentChecker 只检查 thinking/content。修复：
  1. client.py：参数增量逐段 yield StreamChunk(tool_args=...)
  2. tool_engine.py：checker 新增 tool_args 检查（重复词语/重复短语），命中熔断本轮

验证：
  - 3612 真实垃圾（若输出文件存在）数百字符内检出
  - 合成字母表复读检出
  - 正常工具参数（代码文件内容/长命令/markdown/十六进制）不误报
  - 后台线程端到端 stop 置位
  - client 流式 yield 的参数增量拼接等于完整参数，且 finish 时 tool_calls 仍完整解析
"""

import asyncio
import json
import re
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from peng.config.loader import LLMConfig, ProviderConfig  # noqa: E402
from peng.llm.tool_engine import ToolExecutionEngine, _StreamContentChecker  # noqa: E402

CFG = {
    "symbol_threshold": 500,
    "repeated_word_threshold": 6,
    "repeated_phrase_maxlen": 256,
    "overthinking_threshold": 5,
    "thinking_dead_loop_threshold": 10,
    "content_dead_loop_threshold": 8,
    "deg_compiled": [],
}

OUT_3612 = ROOT / "data/output/task-3612.out"


def _checker() -> _StreamContentChecker:
    # 检查器只调用 engine 的静态扫描方法，直接传类对象即可
    return _StreamContentChecker(ToolExecutionEngine, 3617, CFG)


def _feed_sync(checker: _StreamContentChecker, text: str, step: int = 64):
    """模拟流式 feed，返回检出时已消费的字符数（None=未检出）"""
    for i in range(0, len(text), step):
        checker._check_tool_args(text[i : i + step])
        if checker.stop_requested():
            return i + step
    return None


def _purposes_from_3612() -> list[str]:
    """从 3612 真实输出提取两条垃圾 tool_call 的 purpose 文本"""
    if not OUT_3612.exists():
        return []
    found = []
    for ln in OUT_3612.read_text(encoding="utf-8", errors="replace").split("\n"):
        parts = ln.split("\t", 3)
        if len(parts) == 4 and parts[1] == "tool_call" and len(ln) > 50000:
            m = re.search(r'"purpose": "(.*?)"\\n\}', parts[3], re.S)
            if m:
                found.append(m.group(1))
    return found


def test_real_3612_garbage_detected_early():
    """3612 真实垃圾必须在数百字符内检出（实际流出了157KB/175KB）"""
    purposes = _purposes_from_3612()
    if not purposes:
        pytest.skip("3612 输出文件不存在")
    assert len(purposes) >= 2, f"应提取到2条垃圾purpose，实际{len(purposes)}"
    for idx, purpose in enumerate(purposes):
        checker = _checker()
        consumed = _feed_sync(checker, purpose)
        assert consumed is not None, f"垃圾#{idx}（{len(purpose)}字符）未检出"
        assert consumed <= 4096, f"垃圾#{idx}检出过晚：{consumed}字符（应<4K）"
        assert checker.tool_args_loop_detected is True
        assert checker.stop_reason() == "tool_args_loop"
        print(f"✅ 垃圾#{idx}: {len(purpose)}字符 → {consumed}字符处检出")


def test_synthetic_repeats_detected():
    """合成复读：字母表循环 / 单词复读 / 中文长句复读"""
    cases = {
        "字母表": "ABCDEFGH I JKLMNOPQR STUVWXYZ " * 60,
        "单词": "the " * 80,
        "中文长句": "请把长脚本先写入临时文件后再执行该命令以便节省参数空间。" * 50,
    }
    for name, text in cases.items():
        checker = _checker()
        consumed = _feed_sync(checker, text)
        assert consumed is not None, f"{name}复读未检出"
        assert checker.stop_reason() == "tool_args_loop"
        print(f"✅ {name}复读 {consumed}字符处检出")


def test_normal_args_no_false_positive():
    """正常工具参数（代码/markdown/十六进制/长命令/少量同构数据行）不误报"""
    cpp = (
        "#include <cstdio>\n"
        "int main(int argc, char **argv) {\n"
        "    for (int i = 0; i < argc; ++i) {\n"
        '        fprintf(stderr, "argv[%d]=%s count=%d ok=%d\\n", i, argv[i], argc, 1);\n'
        "    }\n"
        "    return 0;\n"
    ) * 5  # 同一函数重复5次属合法内容
    table = "| 名称 | 值 |\n" + "| --- | ---: |\n" + "| item | 1234567890 |\n" * 40  # 40行同值表格（<阈值50）
    hexdump = "\n".join(f"{i:08x}  00 11 22 33 44 55 66 77  88 99 aa bb cc dd ee ff" for i in range(0, 400, 16))
    long_cmd = " && ".join(f'grep -n "pattern_{i}" src/file_{i}.cpp | head -5' for i in range(30))
    data_rows = json.dumps(
        {"items": [{"name": "x", "type": "a", "enabled": True} ] * 12}, ensure_ascii=False
    )  # 12个同构元素（<阈值20）的JSON数据不误报
    args_list = [
        {"filePath": "/tmp/x.cpp", "content": cpp, "purpose": "写入测试用C++文件"},
        {"filePath": "/tmp/x.md", "content": table, "purpose": "写入markdown表格"},
        {"filePath": "/tmp/x.txt", "content": hexdump, "purpose": "写入十六进制转储"},
        {"command": long_cmd, "purpose": "批量搜索多个模式"},
        {"filePath": "/tmp/x.json", "content": data_rows, "purpose": "写入JSON数据"},
    ]
    for args in args_list:
        text = json.dumps(args, ensure_ascii=False, indent=1)
        checker = _checker()
        consumed = _feed_sync(checker, text, step=37)
        assert consumed is None, f"正常参数误报：{args.get('purpose')} 在{consumed}字符处"
    print("✅ 正常参数不误报")


def test_identical_rows_beyond_threshold_detected():
    """同一行重复≥50次（首轮阈值）判定复读：数据行场景的边界确认"""
    text = json.dumps({"content": '{"name": "x", "type": "a", "enabled": true},\n' * 60})
    checker = _checker()
    consumed = _feed_sync(checker, text)
    assert consumed is not None, "60个相同行应判定复读"
    assert consumed <= 4096
    print(f"✅ 60个相同行在{consumed}字符处检出")


def test_large_args_stream_tightens_threshold():
    """二级阈值：半规则复读（单unit连续<20次，首轮严格阈值漏过）累计≥8KB后以content阈值检出"""
    a = "数据目录成本评估" * 18 + "。"
    b = "核心事实一条即可支撑后续工作" * 7 + "，"
    semi = (a + b) * 200  # 每个unit连续重复均<20，仅靠首轮阈值永不检出
    checker = _checker()
    consumed = _feed_sync(checker, semi, step=64)
    assert consumed is not None, "半规则复读流在放宽阈值后仍未检出"
    assert 8192 <= consumed <= 8192 + 4096, f"应在累计8KB后数KB内检出，实际{consumed}"
    assert checker.tool_args_fed >= 8192
    print(f"✅ 半规则复读在{consumed}字符处检出（二级阈值）")



def test_worker_thread_stop():
    """后台线程端到端：feed 垃圾 → stop 置位；feed 正常 → 不置位"""
    checker = _checker()
    checker.start()
    try:
        garbage = "数据目录成本评估" * 200
        fed = 0
        for i in range(0, len(garbage), 32):
            checker.feed("tool_args", garbage[i : i + 32])
            fed += 32
            deadline = time.monotonic() + 0.15
            while not checker.stop_requested() and time.monotonic() < deadline:
                time.sleep(0.005)
            if checker.stop_requested():
                break
        assert checker.stop_requested(), "后台线程未检出复读"
        assert fed <= 2048, f"检出过晚：已feed {fed}字符"
        assert checker.tool_args_loop_detected is True
    finally:
        checker.stop()

    checker2 = _checker()
    checker2.start()
    try:
        normal = json.dumps({"filePath": "/tmp/a.py", "content": "print('ok')\n" * 20}, ensure_ascii=False)
        for i in range(0, len(normal), 16):
            checker2.feed("tool_args", normal[i : i + 16])
        time.sleep(0.3)
        assert not checker2.stop_requested(), "正常参数被误判"
    finally:
        checker2.stop()
    print("✅ 后台线程端到端")


# ==================== client 流式 yield 参数增量 ====================


class _FakeResp:
    def __init__(self, status_code: int, lines: list[str]) -> None:
        self.status_code = status_code
        self.request = object()
        self.headers = {}
        self._lines = lines

    def read(self) -> bytes:
        return b""

    def iter_lines(self):
        yield from self._lines


class _FakeCM:
    def __init__(self, resp: _FakeResp) -> None:
        self._resp = resp

    def __enter__(self) -> _FakeResp:
        return self._resp

    def __exit__(self, *exc) -> bool:
        return False


class _FakeTaskMgr:
    def get_task(self, task_id=None):
        return {"content": "", "info": "[]"}

    def update_heartbeat(self, task_id):
        pass


class _FakeMsgMgr:
    def get_task_manager(self):
        return _FakeTaskMgr()


def _make_client(monkeypatch, tmp_path: Path, lines: list[str]):
    import httpx

    from peng.llm import rate_gate as rg_mod
    from peng.llm.client import GLMClient
    from peng.llm.rate_gate import RateGate

    cfg = LLMConfig()
    cfg.providers = {
        "z-glm5.3": ProviderConfig(
            api_key="k1", base_url="https://api.test", model="glm", enable=True, priority=98
        ),
    }
    cfg.max_concurrent = 0
    cfg._failed_providers_path = tmp_path / "failed_providers.json"
    monkeypatch.setattr(GLMClient, "config", property(lambda self: cfg))
    monkeypatch.setattr(rg_mod, "get_rate_gate", lambda: RateGate(data_dir=tmp_path))

    def fake_stream(self, method, url, **kwargs):
        return _FakeCM(_FakeResp(200, lines))

    monkeypatch.setattr(httpx.Client, "stream", fake_stream)
    return GLMClient()


def _sse(delta: dict, finish: str | None = None) -> str:
    choice = {"delta": delta}
    if finish:
        choice["finish_reason"] = finish
    return "data: " + json.dumps({"choices": [choice]}, ensure_ascii=False)


def test_client_stream_yields_tool_args_deltas(monkeypatch, tmp_path: Path):
    """参数增量逐段到达引擎；finish 时 tool_calls 仍整包完整解析"""
    pieces = ['{"command": "ls -la"', ', "purpose": "查看目录内容"}']
    lines = [
        _sse({"reasoning_content": "先看看目录"}),
        _sse({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                              "function": {"name": "bash", "arguments": ""}}]}),
        _sse({"tool_calls": [{"index": 0, "function": {"arguments": pieces[0]}}]}),
        _sse({"tool_calls": [{"index": 0, "function": {"arguments": pieces[1]}}]}),
        _sse({}, finish="tool_calls"),
        "data: [DONE]",
    ]
    client = _make_client(monkeypatch, tmp_path, lines)

    async def _run():
        chunks = []
        async for c in client.chat_stream(
            messages=[{"role": "user", "content": "hi"}],
            message_manager=_FakeMsgMgr(),
            task_id=None,
        ):
            chunks.append(c)
        return chunks

    chunks = asyncio.run(_run())
    arg_chunks = [c.tool_args for c in chunks if c.tool_args]
    assert arg_chunks == pieces, f"参数增量应逐段yield: {arg_chunks}"
    final = [c for c in chunks if c.tool_calls]
    assert len(final) == 1 and final[0].finish_reason == "tool_calls"
    assert final[0].tool_calls[0].arguments == {"command": "ls -la", "purpose": "查看目录内容"}
    assert any(c.thinking for c in chunks), "thinking chunk 不应受影响"
    print("✅ client 参数增量流式yield，finish整包完整")


def test_engine_checker_on_client_stream(monkeypatch, tmp_path: Path):
    """端到端：client 流出的复读参数增量被 checker 熔断（不再等到 finish）"""
    garbage = "数据目录成本评估" * 500  # 4000字符
    pieces = [garbage[i : i + 40] for i in range(0, len(garbage), 40)]
    lines = [
        _sse({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                              "function": {"name": "bash", "arguments": '{"command": "ls", "purpose": "'}}]}),
    ] + [_sse({"tool_calls": [{"index": 0, "function": {"arguments": p}}]}) for p in pieces] + [
        _sse({}, finish="tool_calls"),
        "data: [DONE]",
    ]
    client = _make_client(monkeypatch, tmp_path, lines)
    checker = _checker()
    checker.start()
    consumed = 0
    stopped = False
    try:
        async def _run():
            nonlocal consumed, stopped
            async for c in client.chat_stream(
                messages=[{"role": "user", "content": "hi"}],
                message_manager=_FakeMsgMgr(),
                task_id=None,
            ):
                if c.tool_args:
                    checker.feed("tool_args", c.tool_args)
                    consumed += len(c.tool_args)
                    deadline = time.monotonic() + 0.15
                    while not checker.stop_requested() and time.monotonic() < deadline:
                        await asyncio.sleep(0.005)
                    if checker.stop_requested():
                        stopped = True
                        break  # 引擎语义：熔断，不再消费后续chunk

        asyncio.run(_run())
        assert stopped, "checker 未在参数流中检出复读"
        assert consumed <= 4096, f"检出过晚：已消费{consumed}字符"
        assert checker.tool_args_loop_detected is True
    finally:
        checker.stop()
    print(f"✅ 端到端熔断：{len(garbage)}字符垃圾在{consumed}字符处中断")
