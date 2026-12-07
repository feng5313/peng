"""事务#3098：思考内容中文本形态工具调用的恢复 + thinking 标签切分修复

现场（事务#3093）：Strata 引擎上的 qwen4-35b 在长上下文 + 高温（thinking_on
temperature=0.99）下把工具调用写成文本塞进思考（reasoning_content），例如
<tool_call><function=grep><parameter=path>...</parameter></function></tool_call>；
provider 未解析成结构化 tool_calls，而客户端旧实现只从 content 里找文本工具调用，
于是每轮都被判"空响应"重试（每次白烧 2~4 万 prompt tokens）。

同时 _parse_thinking_tags_streaming 的标签常量被损坏为 "༌"(U+0F0C) 与 "pmat"
（永远匹配不到），且不识别模型自发的 <thinking>/</thinking> —— 思考永远不结束，
正文与工具调用全被吞进思考通道；标签被拆到多个 chunk 时也会漏判。

本文件锁死修复后的语义：
1) thinking 标签跨 chunk 切分、<thinking> 变体、仅 </think>（sglang）、无标签；
2) 文本形态工具调用提取：sglang XML / <tool_call>{JSON}</tool_call> / 多行参数 /
   非法函数名过滤；
3) content 优先于 thinking 的恢复顺序。
"""

import sys

sys.path.insert(0, "src")

import pytest  # noqa: E402

from peng.llm.client import GLMClient  # noqa: E402


@pytest.fixture()
def client():
    c = object.__new__(GLMClient)  # 纯函数测试：绕过 __init__ 的配置加载
    c.provider = "test-provider"
    return c


def _feed(client, chunks):
    """模拟流式消费：返回 (thinking, content, 结束态)"""
    buffer, in_thinking, thinking, content = "", False, "", ""
    for chunk in chunks:
        info, parts = client._parse_thinking_tags_streaming(chunk, buffer, in_thinking)
        buffer = info.get("buffer", "")
        in_thinking = info.get("in_thinking", False)
        thinking += info.get("content", "")
        content += "".join(parts)
    return thinking, content, in_thinking, buffer


class TestThinkingTagStreaming:
    def test_think_tag_split_across_chunks(self, client):
        """<think> 标签被拆到多个 chunk 时仍能正确切分（旧实现会漏判）"""
        thinking, content, in_thinking, buffer = _feed(
            client, ["<th", "ink>思考", "内容</th", "ink>正式", "回答"]
        )
        assert thinking == "思考内容"
        assert content == "正式回答"
        assert not in_thinking
        assert buffer == ""

    def test_thinking_tag_variant(self, client):
        """"<thinking>/</thinking> 变体必须被识别（#3093 现场模型自发写法）"""
        thinking, content, in_thinking, _ = _feed(
            client, ["<thinking>先看", "代码</thinking>结论：", "有竞态"]
        )
        assert thinking == "先看代码"
        assert content == "结论：有竞态"
        assert not in_thinking

    def test_only_end_tag_sglang(self, client):
        """后端剥离开始标签、只剩 </think> 时，之前的内容视为思考"""
        thinking, content, _, _ = _feed(client, ["思考片段</think>正文"])
        assert thinking == "思考片段"
        assert content == "正文"

    def test_only_end_thinking_tag(self, client):
        """只剩 </thinking>（模型自写变体）同样生效"""
        thinking, content, _, _ = _feed(client, ["思考片段</thinking>正文"])
        assert thinking == "思考片段"
        assert content == "正文"

    def test_no_tags_passthrough(self, client):
        """无标签时全部是普通内容（不应被吞）"""
        thinking, content, _, _ = _feed(client, ["纯正文", "没有标签"])
        assert thinking == ""
        assert content == "纯正文没有标签"

    def test_unclosed_thinking_buffered(self, client):
        """思考未闭合时内容留在缓冲区等下一 chunk，不重复输出"""
        thinking, content, in_thinking, buffer = _feed(client, ["<think>只开了"])
        assert thinking == ""
        assert content == ""
        assert in_thinking is True
        assert buffer == "只开了"

    def test_content_after_end_tag_keeps_xml(self, client):
        """结束标签之后的正文（含文本工具调用）应进入 content"""
        thinking, content, _, _ = _feed(
            client,
            ["<thinking>先想</thinking>调用：", "<function=read><parameter=filePath>/a.cpp</parameter></function>"],
        )
        assert thinking == "先想"
        assert "<function=read>" in content


class TestTextToolCallExtraction:
    def test_sglang_xml_multiple_calls(self, client):
        text = (
            "<tool_call>\n<function=grep>\n"
            "<parameter=pattern>\ninvalidateTexture\n</parameter>\n"
            "<parameter=path>\nD:/work/fcc/src/texture_cache.cpp\n</parameter>\n"
            "</function>\n</tool_call>\n"
            "<tool_call><function=read><parameter=filePath>D:/a.cpp</parameter>"
            "<parameter=offset>10</parameter></function></tool_call>\n"
        )
        tool_calls = client._parse_xml_tool_calls(text)
        assert [tc.name for tc in tool_calls] == ["grep", "read"]
        assert tool_calls[0].arguments == {
            "pattern": "invalidateTexture",
            "path": "D:/work/fcc/src/texture_cache.cpp",
        }
        assert tool_calls[1].arguments == {"filePath": "D:/a.cpp", "offset": "10"}
        assert [tc.id for tc in tool_calls] == ["xml_0", "xml_1"]

    def test_json_tool_call(self, client):
        text = '<tool_call>{"name": "grep", "arguments": {"pattern": "TODO", "path": "D:/src"}}</tool_call>'
        tool_calls = client._parse_xml_tool_calls(text)
        assert len(tool_calls) == 1
        assert tool_calls[0].name == "grep"
        assert tool_calls[0].arguments == {"pattern": "TODO", "path": "D:/src"}

    def test_multiline_parameter(self, client):
        """write 工具的多行 content 参数必须完整保留（只裁掉首尾换行）"""
        text = (
            "<function=write><parameter=filePath>/tmp/x.py</parameter>"
            "<parameter=content>\nimport os\nprint(1)\n</parameter></function>"
        )
        tool_calls = client._parse_xml_tool_calls(text)
        assert tool_calls[0].arguments["content"] == "import os\nprint(1)"

    def test_invalid_function_name_filtered(self, client):
        """思考里的伪代码/示例（非法函数名）不得被当成真实调用"""
        assert client._parse_xml_tool_calls("比如 <function=foo bar> xx </function>") == []
        assert client._parse_xml_tool_calls("<function=>空名</function>") == []

    def test_no_call_returns_empty(self, client):
        assert client._parse_xml_tool_calls("普通正文，没有工具调用") == []
        assert client._parse_xml_tool_calls("") == []


class TestRecoverFromThinking:
    def test_recover_from_thinking_when_content_empty(self, client):
        """content 为空、思考中含完整 XML 调用时，必须从思考恢复（#3093 空响应根因）"""
        thinking = (
            "先确认一下。</thinking>我去看文件："
            "<tool_call><function=read><parameter=filePath>D:/a.cpp</parameter>"
            "<parameter>ignored</parameter></function></tool_call>"
        )
        tool_calls = client._recover_text_tool_calls("", thinking)
        assert [tc.name for tc in tool_calls] == ["read"]
        assert tool_calls[0].arguments["filePath"] == "D:/a.cpp"

    def test_content_takes_priority(self, client):
        """content 与 thinking 都有调用时，优先 content"""
        content = "<function=read><parameter=filePath>/from_content</parameter></function>"
        thinking = "<function=write><parameter=filePath>/from_thinking</parameter></function>"
        tool_calls = client._recover_text_tool_calls(content, thinking)
        assert [tc.name for tc in tool_calls] == ["read"]
        assert tool_calls[0].arguments["filePath"] == "/from_content"

    def test_nothing_to_recover(self, client):
        assert client._recover_text_tool_calls("普通回答", "普通思考") == []
