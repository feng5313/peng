"""事务#4482（refine1 §2.4-1）：announced_next_step 检测单元测试

覆盖中英文正反例（≥12 用例）：
- 中文宣布行动命中（我这就/让我/马上/先来/开始/正在 + 动作词）
- 英文宣布行动命中（let me/I'll/going to + 动词）
- 冒号结尾命中
- 条件性提议不触发（如果/要是/是否/要不要/if/whether/would you/should I/want me）
- 收尾语不触发（先到这/先这样/盯着/等你/让我知道/goodbye/that's all）
- 空文本/纯陈述不触发
"""

import pytest

from peng.llm.announced_next_step import MAX_ANNOUNCED_CONTINUES, _announced_next_step


# === 中文正例（宣布行动）===
@pytest.mark.parametrize(
    "text",
    [
        "我这就去检查一下代码。",
        "让我看看这个文件的内容。",
        "马上运行测试。",
        "我先来读取配置文件。",
        "现在开始修复这个bug。",
        "正在分析日志数据。",
        "好的，我来更新文档。",
        "立刻执行部署脚本。",
    ],
)
def test_zh_announce_hit(text):
    assert _announced_next_step(text) is True


# === 英文正例 ===
@pytest.mark.parametrize(
    "text",
    [
        "Let me check the logs.",
        "I'll run the tests now.",
        "I'm going to fix this bug.",
        "Let's start the build.",
        "I will update the config.",
        "Going to search for the file.",
    ],
)
def test_en_announce_hit(text):
    assert _announced_next_step(text) is True


# === 冒号结尾正例 ===
@pytest.mark.parametrize(
    "text",
    [
        "同时我先排查：",
        "Let me investigate:",
        "接下来要做的事情：",
    ],
)
def test_colon_end_hit(text):
    assert _announced_next_step(text) is True


# === 条件性提议不触发 ===
@pytest.mark.parametrize(
    "text",
    [
        "如果需要，我来改。",
        "要是你同意，我就继续。",
        "是否要我运行测试？",
        "要不要我先看看日志？",
        "If you want, I can fix it.",
        "Whether you agree, I will proceed.",  # whether 排除
        "Would you like me to check?",
        "Should I run the tests?",
        "Want me to update the file?",
    ],
)
def test_conditional_no_hit(text):
    assert _announced_next_step(text) is False


# === 收尾语不触发 ===
@pytest.mark.parametrize(
    "text",
    [
        "我先到这。",
        "先这样吧。",
        "我先停在这里。",
        "我会盯着这个进程。",
        "你等我消息。",
        "让我知道结果。",
        "Goodbye!",
        "That's all.",
        "I'm done for now.",
    ],
)
def test_sign_off_no_hit(text):
    assert _announced_next_step(text) is False


# === 纯陈述/空文本不触发 ===
@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "这个函数的作用是解析配置。",
        "测试通过了，没有问题。",
        "The function parses the config file.",
        "Tests passed successfully.",
    ],
)
def test_plain_text_no_hit(text):
    assert _announced_next_step(text) is False


def test_max_announced_continues_constant():
    """上限常量为 4（可配置覆盖由引擎侧读取）"""
    assert MAX_ANNOUNCED_CONTINUES == 4
