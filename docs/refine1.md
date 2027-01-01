# alma 与 peng 处理编程任务流程对比分析及优化建议（refine1）

> 事务#4372 · 2027-01-01
> 对比对象：`../alma`（alma-server 0.4.3227，Node TS 后端 + Go/MyGo 原生 UI，Electron 目录仅后端）vs `peng`（纯 Python，消息树/事务树 + nest 远程开发）
> 范围：两者处理**编程任务**的流程差异，重点关注风主指出的三点——alma 工具调用效率高、交互响应更智能简洁、几乎没有雷霆思考/死循环问题；以及 alma 的缺点——处理过程中难以插入中间指示；另按风主要求单列 alma 的**缓存命中率保障**机制。
> 方法：通读 alma 12 份设计文档（docs/）、~40 个核心模块源码与注释、829 篇 postmortem 中的 30 篇；通读 peng 的 agent/tool_engine/executor/task/tools/skills/hooks/config 关键函数。所有结论均带源码位置，可逐条核验。

---

## 一、总体架构对比

| 维度 | alma | peng |
| --- | --- | --- |
| 核心循环 | Vercel AI SDK `streamText` agentic loop，`server.ts`（47695 行）集中编排；ACP 外部 agent（Claude Code/Codex/pi 等）经 maxSteps:1 禁用 SDK 循环由 ACP 内部处理 | `ToolExecutionEngine.run_stream`（tool_engine.py:6209，9896 行/184 方法）自研循环；事务=独立子进程（executor.py run_task_process） |
| 停止条件 | `stopWhen=[stopOnAutonomousStepLimit(100步), hasToolCall('AttemptCompletion'), stopOnPendingSteering]`（server.ts:33253） | 空响应重试上限（10）/用户控制信号/max_iterations（默认 65536，形同虚设，tool_engine.py:255 注释自承） |
| 工具上线 | **activeToolSet 分层**：全目录进 selectedTools 供 ToolSearch 中途激活，wire 只上线 tool-model 预选的小集合（tools/activeToolSet.ts） | `registry.get_definitions()` 每轮**全量上线** 23 个内置工具（agent.py:692） |
| 技能 | skill-first：禁止新增内置工具，52 个 bundled 技能经 Skill 工具/Bash 调 CLI（CLAUDE.md） | 内置工具为主 + 6 个技能（Progressive Disclosure 只注入 description，skill 工具加载全文） |
| 上下文管理 | 引擎级自动压缩（80% 触发，context-compactor.ts 2162 行 + 8 个配套模块共 5649 行） | 提醒模型自觉调 compact 工具 + nag（check_progress_and_compact, tool_engine.py:5740） |
| 多代理 | Lead/Swarm/Legion/Board/plan-weave 五套引擎机制化治理 | task-master 技能（39 行文字约定）拆子事务树 |
| 质量闭环 | postmortem/ 829 篇（fix commits 自动生成）+ pre-release CI 检查回归 + eval 基准 | 详尽 commit 信息 + 按事务号命名的回归测试（132 个测试文件） |
| 任务状态 | SQLite 行 + metadata（Node/Go 双端逐字节一致，golden 测试钉死） | PostgreSQL 消息树/事务树分离，checklist 管理短期记忆 |
| 迭代回滚 | 无等价物（git worktree 隔离为主） | **R\<n\> 迭代级回滚快照**（_create_iteration_backup, tool_engine.py:5187：git 快照+history+checklist+外部文件基线） |
| 远程开发 | herdr/computers（hc mesh） | nest（多远端协作，桥接协议） |
| 缓存保障 | 8 项显式机制（见第五章） | 依赖消息序列持久化逐字节稳定 + provider 自动前缀缓存 |

**规模**：alma electron/ 顶层 408 个非测试 ts + tools/ 113 个 + server.ts 47695 行，测试比约 50%；peng src/peng 约 12.7 万行 Python，tests 132 文件。两者都有"巨型核心文件"问题（server.ts / tool_engine.py），但 alma 把可测的**纯规则**抽成独立模块（goal.ts/activeToolSet.ts/legion/battle.ts/swarm/core.ts 等"I/O 与规则分离"），peng 的规则与 I/O 混在 tool_engine 中。

---

## 二、P0 建议：直接针对"雷霆思考/死循环/工具效率/交互简洁"

### 2.1 工具上线分层 + ToolSearch（工具调用效率的根）

**alma 做法**（tools/activeToolSet.ts、tools/toolSearch.ts、PM-011/PM-126）：
- 完整目录始终加载进 `selectedTools`（AI SDK 启动后无法追加工具），`activeTools` 是 **wire 过滤器**，每轮只上线精简集合；其余经 `ToolSearch`（小模型语义匹配，返回 `{tools[], reasoning}`，30 分钟缓存）中途按名激活。
- 初始集合 = `ALWAYS_ACTIVE`（ToolSearch/AskUserQuestion/生成式 UI）+ tool-model 预选 + `TOOL_COMPANIONS`（Bash→[BashOutput, KillShell]，Task→[TaskOutput]：**父工具绝不能脱离"完成/取消它"所需的工具被暴露**）。
- 两条硬不变量：wire **绝不能是全目录**（PM-011：auto 选空时漏过滤发全部 ~145 个工具，潜伏 5 个月，浪费 token 且触发 Anthropic 工具数检查）；常驻工具**绝不能静默丢失**（PM-126）。集中构建 + `guardActiveToolsInvariant` 响亮报错且 fail-safe（server.ts:32990）。
- 动态加载的工具在后续轮次保持上线（turnLoadedTools）；历史消息中引用的延迟工具的错误会被剥离（withoutLoadedToolErrors）。
- 用户手工勾选工具的 chat 严格只给勾选的（turn-tool-gate.ts，Discord 投诉"没选的工具不该可调用"）；用户关闭全部技能则 Skill 工具从目录层彻底移除（turn-skill-gate.ts）。

**peng 现状**：`registry.get_definitions()` 每轮全量上线 23 个内置工具（含动态 description），单轮工具定义可占数千 token 且每轮重放；无按需激活层；无工具名模糊解析（`ToolRegistry.execute` 对不存在/已禁用名直接抛 ToolNotFoundError 烧一个往返，registry.py:221/224）。

**落地步骤**：
1. 在 `ToolRegistry.get_definitions()` 上加 `active_tools` 过滤参数：常驻集（read/grep/glob/bash/edit/write/line_edit/compact/task/skill/wait）+ 其余（websearch/webfetch/nest/mcp/input/window/shot/lsp 等）按需激活；新增 `tool_search` 内置工具（小模型语义匹配或简单的 description 关键词匹配起步）。
2. 工具名解析加 `resolve_tool_name`：归一化匹配（filePath/file_path 同）→ 别名表 → 命名空间剥离（"functions.Read"→"Read"）。
3. 不变量测试：wire 工具数上限、常驻工具不丢失（参照 activeToolSet.test.ts 的两条硬不变量）。
4. 风险：工具列表变化会破坏提示词缓存前缀（alma 用 lastInteractiveTurnSettings 继承解决，见第五章）；peng 需保证"同一事务内 active 集合单调不减"或只在事务边界变化。

### 2.2 工具调用确定性自修复（不把校验错误抛回模型烧往返）

**alma 做法**（tools/toolCallRepair.ts，接入 AI SDK `repairToolCall` 钩子，chat+subagent+/api/tools/invoke 三路）：
- `healToolInput(schema, rawInput, toolName)` 按 JSON Schema 修复弱模型畸形调用：数字参数写成字符串（"50"→50）、**明显错误的参数名**（`KEY_ALIASES`：path/file/filename→file_path，仅当错误键不是 schema 属性且候选是——Grep 真实的 `path` 参数永不被改）、缺失有安全默认值的必填字段；`jsonrepair` 修坏 JSON；`HealResult{input, changed, notes}` 记日志。
- `resolveToolName` 四级解析：精确→归一化键→别名表→命名空间剥离（Gemini 有时写 "default_api:AttemptCompletion"）。
- 理由：把校验错误抛回模型烧一个往返，且弱模型重试常以同样方式再失败。

**peng 现状**：空参数重试 3 次后放行让工具报错（#3279 熔断，哲学正确）；但数字字符串/参数名别名/坏 JSON 等可确定修复的情形仍走"报错→模型重试"往返；无工具名模糊解析。

**落地步骤**：
1. 新建 `src/peng/llm/tool_repair.py`：`heal_tool_input(schema, raw)` 实现三条规则（数字字符串、KEY_ALIASES、安全默认值），纯函数 + 单测。
2. 在 `ToolExecutionEngine` 解析 tool_calls 后、执行前调用；changed 时写 output 日志一行（可诊断）。
3. `ToolRegistry.execute` 前加 `resolve_tool_name`。
4. 风险：只修复"确定性可逆"的错误，凡需猜测一律不修（alma 原则）。

### 2.3 分析型/小模型调用关闭思考 + 推理等级分层（减少"雷霆思考"延迟）

> ❌ **风主否定（#17937），已回滚（444f0c7）**：peng 并无"小模型自动调用模式"——`use_small_model` 仅用于 assistant_prompt（消息快速回复）与 task_manager_prompt（事务总管定时）两个独立提示模板，不存在 alma 的 tool-model（标题/分类/工具选择）分析调用层，本节把 alma 场景误搬到 peng。原 §2.3 实施（模板 thinking 字段/resolve_small_model_thinking/llm.small_model_thinking 配置/测试）已全部撤销。peng 的"雷霆思考"治理仍依赖既有 thinking_dead_loop/overthinking 检测 + 异步流内容退化检测，以及 §2.4/§3.2 的结构性约束。

**alma 做法**：
- `aux-reasoning.ts` / `aux-thinking-off.ts`：tool-model 调用（工具选择、技能匹配、标题、记忆查询改写）和发送周边短调用不需要推理，却付延迟与配额——推理模型留 provider 默认（OpenAI/Codex medium）会耗尽 2s head start 与 1.5s 改写预算，每次发送的选择被丢弃却烧了配额（X: @Xezn_w）。统一映射到 provider 可请求的最少思考（`thinking:{type:'disabled'}` 等按 provider）。
- `reasoning-levels.ts`：按模型推断推理等级（Codex/Cursor 目录、DeepSeek 折叠 low/high/max、gpt-5.6/6 支持 max；Ultra 故意不推断——Codex 客户端预设非 wire 值）。
- `pre-turn-analysis.ts`：工具/技能选择只是 **head start**（默认 2s，用户可设 1..30s），未返回则用日常工具+ToolSearch+按名加载技能；记忆检索必需故等满 30s，但查询改写只等 1.5s 后用用户原词搜索；空记忆库不改写不嵌入。

**peng 现状**：`thinking_mode=auto`、`thinking_budget=4096` 全局统一，小模型调用（assistant_prompt/task_manager_prompt，use_small_model=true）无独立思考控制；无推理等级分层。

**落地步骤**：
1. `GLMClient.chat_completion` 增加 `thinking_override` 参数（复用 @think 标签已有的 low/medium/high/xhigh/max/enabled/disabled 解析，tool_engine.py:5480-5560）；`small_model=True` 的调用默认 `disabled`（可配置 `llm.small_model_thinking`）。
2. prompts.jsonp 模板级 `thinking` 字段（assistant_prompt/task_manager_prompt 设 disabled）。
3. 风险：某些小模型（GLM 系列）disabled 思考可能影响回答质量，按模板而非全局配置。

### 2.4 分层的"未完成"判定与自动续跑（消除"说好的然后没下文"）

**alma 做法**（server.ts:34450-34470 AutoContinue + announced-next-step.ts + goal.ts + attemptCompletion.ts）：
- **工具未完成续跑**：`stoppedUnfinished = stoppedMidTools || truncated || unfinishedTools || (unrecognisedStop && toolCalls>0) || cutOffTool` → 视为未完成自动续跑，日志写明"finishReason=X 但 N 工具调用 M 结果——视为未完成"（可诊断不猜 provider 词汇）。
- **宣布下一步续跑**：`announcedNextStep(step)`——回合最后一步**宣布要做某事却无工具调用就停止**（"好的，我来看一下。"/冒号结尾"同时我先排查…："），用户被迫反复输入"继续"。条件性提议（"如果需要，我来改"）或收尾语（"我先到这"）视为回答非宣布。命中注入 `ANNOUNCED_NUDGE`，`MAX_ANNOUNCED_CONTINUES=4` 防无限。
- **Goal 独立评估器**（goal.ts，参照 Claude Code /goal）：turn 结束后由**另一个小快模型**判断完成条件 yes/no 带理由，No→以理由为指导开新 turn；"worker 是自己是否完成的糟糕判断者"。MAX_EVAL_RETRIES/MAX_GOAL_TURNS 兜底；所有"是否再花一轮"的决定为纯函数集中可测。
- **AttemptCompletion**：结构化完成信号防过早停止（源自 avante.nvim，针对 Gemini）。
- **子代理步数预算**（agentExecutor.ts:2172-2210 + emptySubagentResult.ts）：`maxSteps`（默认 100，Settings 可配），`remainingSteps`→`stopWhen=stepCountIs`；每步 `budgetStep` 注入 "Step budget: this is step X of N. Y more step(s) may call tools; after that you must write your final answer."；最后一步 `toolChoice:'none'` + `FINAL_REPORT_NUDGE`。子代理无最终答案完成时 `describeEmptySubagentResult` 说明它做了什么/为何无摘要，**"Task completed successfully." 比没有更糟**（父无法区分真结果与空结果）。

**peng 现状**：无 finish_reason=length/工具调用残缺的未完成判定；无"宣布下一步却停止"检测（代码与配置均无）；完成判定=模型自报（report 工具 progress=100 门禁，executor.py:211 complete_task），即"worker 是自己的完成判断者"；子事务无步数预算（max_iterations 65536，0.8×时才警告 iteration_limit_warning，tool_engine.py:8915）。

**落地步骤**：
1. `ToolExecutionEngine` 回合结束处（无 tool_call 的最终响应）加 `announced_next_step(text)` 检测（移植 CN_ACT/EN_ACT/SIGN_OFF/CONDITIONAL 正则与 lastClause 逻辑，纯函数），命中且连续<4 次则注入 nudge 继续。
2. 检查 provider 返回的 `finish_reason`：`length` 或 tool_calls 残缺（有 call 无 result）视为未完成续跑。
3. `max_iterations` 默认改为有意义值（如 500），并在子事务（`--small-model` 或由父事务创建的子事务）注入 `budget_note`（第 N/500 步，剩余可调工具步数）与最后 5 步强制收尾提示。
4. 可选（P1）：report 工具增加 `evidence` 结构字段（见 4.2），由父事务/独立小模型评估而非自报。
5. 风险：announced 检测误判会把"条件性提议"当宣布——严格移植排除表；中文正则覆盖面需用真实日志回归。

### 2.5 中途指示 steering（alma 的优点，peng 恰恰是弱项）

**alma 做法**（server.ts:4591 pendingSteeringMessages / generation-registry.ts:119 SteeringQueues / steeringModelMessages.ts / foregroundTaskPromotion.ts）：
- 用户在回复流式进行中发消息 → 入 `SteeringQueues`（Map<threadId, msgs[]>，onChange 同步 Go 注册表）→ `stopOnPendingSteering` 让当前 step（含工具结果）完成后停止 → `steeringModelMessages` 折叠进模型消息（走与正常发送相同的附件管道，图片内联不走 localhost URL——否则远程 API 400）→ 继续 turn（新 assistant 气泡）。
- 队列非空触发 `onQueued` → **前台 Task 降为后台**（前台 Task 占住 step 直到子代理完成，用户消息曾坐在整个等待之后，聊天只显示"thinking"，X 用户投诉）；`taskOutput` 的阻塞等待同样被 steer 结束（TASK_OUTPUT_STEERED_MESSAGE）。
- 无运行中 turn 时 `source='steering-followup'` 自动触发；turn 停止后仍有 queued steer→自动续跑。

**peng 现状**（tool_engine.py:4246-4366, 4572-4680, 6476-6495）：`_has_pending_interrupts`（0.5s 节流）只响应 cancel/pause/resume/restart 控制信号；`_has_urgent_interrupts`（1s 节流）只响应**感叹号开头**（半角 !/全角 ！）的未读 info/回复——打断思考流 + 运行中 bash 进程；**普通（非感叹号）回复/info 不打断思考，仅在迭代边界（一轮工具调用循环完成后）注入**。根事务查新回复（_get_unread_reply），所有事务查 info（_get_task_info）。这是风主感知"alma 难以插入中间指示"的反面：peng 其实有此能力，但**默认路径要等迭代边界**——一个长 bash/长思考期间普通指示进不来，必须靠用户知道"加感叹号"这一隐性约定。

**落地步骤**（peng 在此维度反超 alma）：
1. 把"感叹号=紧急"的约定**显性化**：系统提示词注意事项加一条；`task msg`/`info` 命令帮助注明；WebUI 输入框占位提示。
2. 迭代边界粒度细化：在**工具批次内**每个工具完成后（而非整批后）检查一次 `_has_pending_interrupts`（仅普通消息，不动思考流），让 `read/bash` 批次期间的指示更快到达。
3. 长思考期间普通消息的"软打断"：thinking 流超 60s 且有非紧急未读消息时，在下一个 chunk 边界按 urgent 路径处理一次（可配置 `llm.steer_after_seconds`，默认 0=关闭以保持现有语义）。
4. 风险：频繁打断思考会加剧"雷霆思考"（思考被截断后重想的 token 浪费），故第 3 条默认关闭、按需开启。

### 2.6 系统提示词行为规范（交互"智能简洁"的软实力）

**alma 做法**（turn-prompt.ts 926 行，`assembleBasePrompt` 纯函数 + golden 测试锁基线）关键段落：
- **AGENTIC EXECUTION**：需调工具时**先一句简短确认**（"let me check"/"on it"）再调第一个工具，让用户立刻有反馈，不超过一句。
- **COMMITMENT ENFORCEMENT**：说了"我去做"必须同一回复发起工具调用，**禁止纯文本承诺后停止**（最恶劣行为）。
- **PROACTIVE UPDATES**：子代理完成/遇障碍/里程碑**立刻主动汇报**，像 Slack 同事，不让用户追问；**委托不等于完成**，turn 要等子代理，禁止以"agents 正在运行"结尾却结束回复。
- **ACCEPTANCE ON THE TASK'S TERMS**：**按任务原文标准验证，不按自己复述验证**——典型失败是"验证了错误的东西并通过"（自己分解自洽而 grader 分解不同）；标准是减少类时要测实际输出中该量真的下降；有歧义时两种解读都算，不一致即回到任务文本找裁决。
- **LAND THE ANSWER EARLY**：任务指名的输出文件**一有当前最佳答案就先写盘再原地改进**（运行可能随时被杀，只存在于推理中的答案=零分）；耗时步骤前先写下"若永不完成要留什么"。
- **SKILLS FIRST**：技能优先→skill search→ToolSearch/Bash 回退；**"一种方法失败两次就换而不是重复"**——做不了任务某部分时不重试也不悄悄丢弃，查可用技能/模型找能做的，一句话告知切换了什么。
- **SELF-EVOLUTION**：重复同类任务或形成有效工作流→主动创建 SKILL.md 教未来的自己。
- **OUTPUTS CONVENTION**：只读任务不建报告/计划/临时脚本（与 peng"保持工作目录整洁"一致）。
- 工具组摘要（tool-group-summary.ts）：一段思考+工具调用序列折叠为小模型生成的一行人类可读摘要（SHA-256 段键持久化复用、非阻塞批量+熔断）——**UI 层的"简洁"**。

**peng 现状**：system_prompt（prompts.jsonp 0.1.2）为通用专家准则+注意事项（专业、严禁简化 fallback、单次写入/思考上限、compact 精简等），**无上述行为级规范**；有独特的 PUA 周期自检（每 16 轮 tool_call 迭代注入六问，tool_engine.py:8905）。

**落地步骤**：
1. prompts.jsonp system_prompt 增补（保持现有准则）：①先一句确认再调工具 ②禁止纯文本承诺后停止 ③里程碑主动汇报 ④按任务原文标准验证 ⑤结果文件先写盘再改进 ⑥一种方法失败两次就换。
2. 风险：系统提示词变长增加每轮前缀 token（一次性，缓存命中后成本可忽略）；需 golden 式回归（快照对比）防漂移——peng 可加 `tests/unit/test_prompt_golden.py` 锁定 system_prompt 渲染结果。

---

## 三、P1 建议：上下文管理与防护体系升级

### 3.1 引擎级自动压缩（从"模型自觉"到"宿主保证"）

**alma 做法**（压缩子系统 5649 行，13 篇 postmortem 打磨出的设计）：
- **触发**：`AUTO_COMPACT_DEFAULTS={enabled:true, threshold:80, keepRecentMessages:4}`（shared/lib/autoCompactDefaults.ts 单一默认源——曾因 server 端无默认层把压缩当 DISABLED）；AI SDK `prepareStepCompaction` 钩子实现**回合中途压缩**（server.ts:19882），长任务不中断；子代理同样有中途压缩（subagentCompaction.ts，PM-254 缺陷④）。
- **切分策略**（context-compactor.ts compactContext）：`getClearingAwareKeepIndex`（token 预算感知，PM-143：固定保留 N 轮在 agentic 线程无效——token 集中在最近轮的工具结果里，压缩后 usage 不降）→ `findWithinTurnPartSplit`（**轮内 part 级切分**，PM-248：单条巨型 assistant 行 1678 次工具调用被"保留最后一轮"整行保留，手动压缩把 88%"压"到 513%）→ `shouldFoldEntireTail`（最新一轮单独超窗则全部折入摘要）；turn 的 user 消息保持 live 让模型保留精确 ask。
- **摘要结构**（PM-357/PM-358）：固定骨架 `## Active work`（一屏结论：Original request / Done / In progress / Not done / Promised / Waiting on / First next action / Hard facts 逐字）→ `## Constraints`（用户原话+日期）→ `## Decisions`（决定—原因；失败尝试一行 `✗ … — don't retry`）→ `## Context`（按主题不按时间）；写作规则：每行可执行/可核对、硬事实反引号逐字、每事只写一次、工具输出只留结论、"开始了没看到结束"算未完成、300–1200 词上限 2500。
- **代码保证而非 prompt 保证**（compaction-checkpoint.ts finalizeSummary）：四标题各一次按序（空写 None）；合并时上一份摘要的 Constraints 行/Hard facts 行，其逐字值（code span/引号）新摘要不再含且无同标签更新→放回（单行标签才算更新，且需 `updatesValues` 每个标识符都有同形新值）。"一条事实一旦进了摘要，后面压缩多少次都不会丢"。
- **Active work 兜底**（active-work.ts ensureActiveWork，幂等）：每条压缩结果上解析区块，缺失字段按序从上一份摘要→落盘 active-work.md→todos→原始对话补齐；压缩后**首次生成**注入 `<system-reminder>`"继续未完成项，不要重新开始"（仅模型可见，从不写成消息行）。
- **标识符清单 + 间隙补遗**（PM-357，compaction-identifiers.ts / compaction-gaps.ts）：提示词规则"保留每个标识符"几乎无效（模型得先找到它们），代码提取 transcript 中每个像句柄的 code span/裸 URL（路径/id/版本/分支/哈希）带所在行供核对；第二次短调用逐项判 keep/drop（Chain of Density）。
- **工具输出清理**（tool-output-clearing.ts）：压缩时保留尾部中数百个小输出累积仍近阈值→清理较旧的（`CLEAR_MIN_CHARS=600`、`KEEP_LAST_RESULTS=3`、`MIN_SAVED_TOKENS=8000`、`MAX_PROTECT_TOKENS=40000`），每个变一行 `[Output cleared to save context:…]`，全文进归档；边界 `toolOutputsClearedThrough` 存 user 行 metadata，**后续请求发相同注释保 prompt cache 稳定**。
- **归档与可寻址**（compaction-archive.ts）：压缩前把要折入的消息完整转储（工具输出不截断）到 `~/.config/alma/compaction-archive/<threadId>/<seq>-<ts>.md`，摘要带固定指针块列出全部归档，agent 可 Read offset/limit 或 grep 原件——"摘要漏了路径/命令/错误串只能猜"的问题终结。
- **如实标记**（compaction-truncation.ts）：摘要模型失败走 fallbackCompaction 丢旧消息无摘要时，分隔线说"截断"而非"摘要"（曾让丢历史的线程看似平滑压缩）。
- **一致性**（PM-678/PM-254/PM-412/PM-249）：DB 标记跟随请求切点（请求切分与 DB 标记各按重量独立算→每轮都压）；摘要消息 wire 位置正确（曾放在保留尾部之后"先正文后摘要"）；压缩写入单一 SQLite 事务（compact-persist.ts，读者永不见"已标记无摘要"中间态）；**live-only 压缩必须在所有结束路径持久化**（停止/看门狗/报错/steer 换气泡曾都不写→60% 涨到 400%）；重建会话用压缩后历史并重置步数门控（AutoContinue 曾用未压缩历史+门控算 0-100 负数→续跑 799.8%）。
- **状态指示配对**（PM-469/PM-337）："Compacting…"条的开启/关闭必须在取消/断连/重连所有路径配对，UI 不能仅依赖一次性事件启停。

**peng 现状**：`check_progress_and_compact`（tool_engine.py:5740）达 `compact_hint_high_ratio=0.88` 时提醒①checklist 记录②compact(force)③clear_thinking，nag 8 轮；`context_too_large` 持续紧张则提示 `task restart`（每 3 轮一次）；全部依赖模型自觉。token 计量精确（max(API 真实 `_prompt_tokens`, 估算值)，#2061/#2114/#3875 口径对齐，优于 alma 的估算器）；`MessageHistory.compact`（2297，保护头 5 尾 6 只截短不摘要）仅在空响应重试时调用；compact 工具按 id/ts+part 精确寻址（peng 独有优势）；R\<n\> 迭代回滚快照。checklist 是 peng 的"交接文档"（落盘、带 progress），优于 alma 的 todos 进程内存，但无代码骨架保证。

**落地步骤**（渐进，不推翻 checklist 路线）：
1. **压缩结果结构化**：`task restart` 前的 checklist 记录提示改为要求固定骨架（Active work/Constraints/Decisions/Context 四段），并在 `ChecklistTool.write` 时用代码校验（标题各一次、空段写 None）——相当于把 compaction-checkpoint 的"骨架保证"搬到 checklist 上。
2. **自动压缩兜底**：当提醒 nag 8 轮模型仍不压缩且 token>95% 时，引擎自动执行"截短式压缩"（复用 MessageHistory.compact）并把被截短内容完整落盘 `data/compaction-archive/task#N/<seq>.md`，在 history 注入一行归档指针（含路径+"可 read/grep 原件"）——对应 alma 的 archive + 如实标记"截断非摘要"。
3. **工具输出清理**：在 compact_by_id 的候选表（引擎已生成）里对 >600 字符的工具结果默认给"一行注释+归档路径"的 replace 建议；模型 Accept 即批量执行。
4. **硬事实保护**：checklist 的"重要决策依据"段用代码提取 code span/路径/哈希形成 `hard_facts` 列表，restart 后首轮注入 `<system-reminder>`（hard_facts 原文+"继续未完成项，不要重新开始"，仅进 history 不进 output）。
5. 风险：自动压缩会使前缀缓存失效（compact 工具 force 已注明）——仅在模型不作为时兜底，保留现有"模型自觉优先"路径；所有新注入必须仅模型可见。

### 3.2 循环与退化防护：从"事后检测"前移到"结构性预防"

> ⚠️ **风主#17937 修正（444f0c7）**：① "每 10 轮 budget_note / 0.8× 后每 3 轮 critical 催促收尾"**已撤销**——打乱大模型工作节奏，且与 compact 机制冲突（0.88 阈值的"checklist→compact→clear_thinking"提示与 0.8×max 的"checklist→report 收尾"提示交替注入，指令互相矛盾）。② 达上限处理改为**与上下文紧张同一套自愈路径**：注入"记录 checklist → `task restart {task_id}`（禁 --force）"引导 + 一个宽限迭代；宽限轮仍未 restart 则 pause 兜底（可恢复，绝不 kill），**不再催促结束**。保留下列已验证有效的项：max_iterations=300 硬上限（`@max=N` 可按事务覆盖）、同批去重、finish_reason=length 续跑、announced_next_step。

**alma 做法**：
- 结构性预防：`MAX_AUTONOMOUS_TOOL_STEPS=100`（server.ts:1178）硬上限 + 子代理步数预算自知（budgetNote 每步告知）；`stream-idle-timeout.ts` 看门狗空闲上限 4× 基础（cron 5×），**不按模型 id 猜测是否思考**（曾 1×/3×/4×猜测致网关排队/静默思考被 60s 切断）；`tool-call-dedupe.ts` 模型边界去重重复 call_id（代理重发已完成 function call 致上游拒绝）；`hermes-split-tool-calls.ts` 思考模型在 reasoning 中开 `<tool_call>` 在 answer 中闭合的跨段修复；`loop.ts`（线程级定时重跑，与 goal 配合，7 天+迭代上限必过期——常驻应用中静默烧 token 的循环必须可过期）。
- 检测型：无 peng 式流内容重复检测——alma 的"几乎没有死循环"更多来自**结构约束**（步数上限/预算自知/工具自修复/宣布下一步续跑/goal 评估器）而非检测。

**peng 现状**（检测体系完备但全是事后型）：`_StreamContentChecker`（2416-2736，后台 daemon 线程异步检测重复词/短语/相似行/符号输出，事务#3166，风主要求异步不拖慢速度）；`_check_cross_iteration_loop`（3619，SequenceMatcher 与 8 轮窗口比较，全 edit 0.95/否则 0.90）；`_check_repeated_short_reads`（3550，同文件反复短读取）；`_error_signature`（3759）报错去重；`_mark_provider_blocked` 限流熔断；空参数重试 3 次熔断（#3279）；空响应重试 10 次→清上下文 restart（经熔断器，15 分钟内第 3 次起改 pause）；`degenerate_loop_patterns` 正则；`thinking_dead_loop_threshold=10`/`content_dead_loop_threshold=8`/`symbol_output_threshold=500`；干预文案质量高（overthinking_warning/thinking_dead_loop_intervention，config/peng.json llm.prompts 节）。**缺陷**：`max_iterations=65536` 形同虚设（代码注释自承），iteration_limit_warning 在 52428 轮才触发；无步数预算自知。

**落地步骤**：
1. `max_iterations` 默认 65536→300（可配置），0.8× 起 `budget_note` 注入（每 10 轮一次"第 N/300 轮，剩余可调工具轮数"），达上限强制走 report 流程或 pause（非 kill）。
2. 子事务（由父创建）默认 `max_iterations=150`。
3. 工具批次内重复 call 去重：同批次中 (tool_name, args_json) 完全相同的调用只执行一次，结果回填（防 provider 重发）。
4. 风险：300 轮对超大型重构可能不够——由 @max 类标签或 task 属性可覆盖；报告流程而非硬停，保证 checklist 先落地。

### 3.3 多代理治理：补"证据与验收"的结构化要求

**alma 做法**：
- **Lead "Check, don't trust"**（lead/skill.ts）：报告必须说明**跑了什么、显示了什么**，对照 brief 读（`alma lead read <n>`）；证据缺失/不覆盖 brief/站不住→`alma lead send <n>` 打回。一份 digest 按 Needs you / Finished / Running 分组（含"每个答案导致什么结果"）；不亲自做 thread 工作、同一任务不开第二线程。`--isolated` 隔离审查：子线程只收 brief+安全规则，无个人记忆/用户画像/项目背景/父线程标题——用于盲审/红队/独立估值。
- **Lead 工具门**（lead/gate.ts leadBashGate）：lead chat 的 Bash 只许 `alma …` 与文本过滤器，**引擎层强制"指挥者不干活"**；herdr 侧用 PreToolUse hook gate。
- **Legion**（docs/legion.md）：常设小队 roster（角色 cmd/eng/rev/sco、阵型 relay/pincer/race/cover、standing orders 预算/时限/禁 push main、objectives 决定胜负的测试命令、战绩/MVP 晋升、rework 计入 unit 记录、lessons 注入 brief）；briefing（斥候读码→指挥官 plan→用户 confirm）→battle 逐 round→debrief 跑 objectives 定胜负；4s 轮询成员状态、30s 算 spend，**超预算暂停并 ask（raise/end）**（legion.ts:991-999）；bases=计算机 slots 按最闲分配。
- **plan-weave**（.alma/plan/ 文件驱动任务图）：tasks[] 含 `deps` 与 `acceptance` 验收标准，blocks[] 分 implementation/review，claim→execute→submit 循环 + review gate 打回 feedback/rework；全部为可检查文件（plan.json/state.json/results/*.run-N.md/*.review-N.md），重启可恢复、可审计、可手工修复。
- **Board**（docs/board.md）：kanban 四列随 chat 状态自动移列，server 统一执行规则；issue 双向同步经用户自己的 gh/gt/tea CLI（Alma 不存 token）；看板声明式配置可存项目内 `.alma/boards.json` 经 git 共享（运行态只在本机）；`gather` 确定性把未归属 chat 收为 tracked card。
- **Swarm**（docs/swarm.md）：共享 board 帖子寻址（@name 唤醒、#4 引用、[done]），doorbell 键入成员 pane，stall 监视 3 分钟无人工作→monitor 发 stall 帖（10 分钟一次最多 3 次）。
- **board-autopilot**（RFC，零代码）：宿主裁决零信任自报——Agent 只提假设；`VerifySpec{command,timeout,metric parser,frozenPaths 黑名单(默认保护 *_test.go),mutablePaths 白名单,reviewGate 异构模型零上下文审查,simplicityBias 净删代码视为 Kept}`；Scope Guard `git diff --name-only` 对 frozen 防 reward hacking；Baseline 先行；Shared Attempt Ledger（≤1500 字符：全局 SOTA/top kept/**recent dead ends do NOT repeat**/next ideas）；失败尝试挂隐藏 ref 保持 git log 干净又可追溯；多 track 赛马 + 预算熔断 + 忙超时 interrupt 止损。
- **harnessGrading**（tools/harnessGrading.ts）：评估器 JSON 报告→harness 可信评分，**verdict 由代码按合同计算绝不取自报告**：每标准恰评一次、真布尔 passed、分数达阈值；缺失/重复/畸形即 fail——空报告/跳过标准/失败上写 overallPassed:true 不能通过。
- **missionHarness**：Anthropic "Harness Design" 的 GAN 式 Planner→Generator→Evaluator，sprint 合同（registerSprintContract）+结构化评估+迭代。
- **状态级联**（lead-status-cascade.ts）：父 done/archived→子跟随，Undo 只恢复其级联的子。

**peng 现状**：task-master 技能（39 行）——复杂度评估→拆子事务树（只建第一层递归）、父建 worktree+分支、info 传信息（禁 message）、每 2 分钟 sleep 监督、**必须经"工作审查测试验收"子事务**（report 查看+git diff 核验+部署测试验收）、对抗模式（执行者 vs 审核监督者轮替）；ReportTool 门禁=progress=100 + daemon 清理；`_validate_task_cost`（manager.py:841）breakdown 与 total 偏差告警；InfoTool 运行状态门禁（#2885）。**缺陷**：验收结论由模型自写、无结构化 Evidence 要求；无子事务预算熔断（`daily_token_budget` 仅 refine_llm 配置存在，src/peng 无执行代码）；无 dead ends 账本；状态在 DB 不可手工修复。

**落地步骤**：
1. `ReportTool` 增加结构化 `evidence` 参数（JSON：`changed_files[]`、`checks[]{command, result_summary}`、`unchecked[]{what, why}`）——父事务/验收子事务读取并**校验非空**（缺则 info 打回，对应 Lead "evidence is missing"）；report 时 `_validate_task_cost` 已有，增加 `_validate_report_evidence`。
2. 子事务预算：`create_subtask` 支持 `--budget-tokens N`（写 task 属性），executor 每轮累计 cost 超 80% 注入 budget_note，100% 暂停并 info 父事务（raise/end）。
3. 审查子事务默认 `--isolated` 语义：仅读被审事务的 content+report+git diff，**不读**其 checklist 历史与 info 对话（防被审者叙述偏见）——在 task-master 技能与 `subtask --prompt` 中体现。
4. dead ends 账本：事务表加 `dead_ends` 字段（模型在 checklist 记录"✗ 尝试 X 因 Y 失败——don't retry"，restart/压缩时注入到新上下文）。
5. 风险：Evidence 校验过严会让 report 变成填表负担——只校验结构非空与命令条数≥1，不校验内容真实性（真实性由验收子事务的 git diff+测试覆盖）。

### 3.4 知识沉淀闭环：postmortem 机制与技能自动提取

**alma 做法**：
- **postmortem/**：829 文件（编号 001→813 连续递增，P0–P3 分级），`scripts/postmortem-generate.ts` 用 Claude 把 fix commits 分组生成报告并 PR 合入；格式从中文表格式演进到 What happened / Cause / Fix / Checks 四段式（Checks 写明测试文件名与覆盖场景）。**CLAUDE.md 第 39 行**："Before investigating issues, fixing bugs, or implementing new features, always search the `postmortem/` directory"——调研/修 bug 前必查成为硬规则；P0 规则族（Thread Message State，见 011/012/364）直接写进 CLAUDE.md 供每次注入。
- **pre-release CI**（.github/workflows/postmortem-check.yml + scripts/postmortem-check.ts，DeepSeek API）：分析 release 区间 commits 是否可能触发已记录问题→自动调 Claude Code CLI 修复→PR；post-release 自动生成报告。**"发版前让机器读自己的伤疤"**。
- **skill-extraction.ts**：thread 结束后用小模型分析是否值得沉淀为技能（`skillExtraction{enabled, minToolCalls, autoSave}`），长 agentic 线程按**对数次**分析（工具调用数达 max(minToolCalls, 上次分析时调用数)才再分析），autoSave 关则 SuggestedSkill 卡片由用户创建/丢弃；配套 frontmatter-repair.ts 修坏 YAML（含 ": " 的纯值按作者意图加引号）。
- **memory-service.ts**（1624 行）：SQLite-vec 向量记忆，`MEMORY_SUMMARIZATION_PROMPT` 只提取跨对话可复用的重要信息；memory-sleep-service 分层整理（Layer1 规则无 LLM：精确重复/TTL 过期→Layer2 向量自相似聚簇→Layer3 LLM 合并）；perf 基线实测 O(N²) 两两 cosine 1.3–1.6s（docs/perf/）。
- **性能基线先行**（docs/perf/baseline-*.md）：优化前 `scripts/perf-baseline.sh` 建可复现基线（真实 988MB 生产 DB + 合成 fixture，EXPLAIN QUERY PLAN 证明，p50/p95/max + Heap Δ 表，含**证伪项**：addMessage sub-ms 非瓶颈）。
- **eval/frontierharness**：容器化编程基准（Terminal-Bench 2.1 + DeepSWE），headless Alma 经 ssh→docker shim 在容器内跑真实 agent 循环，上游 verifier 判分，每任务一 JSON 可断点续跑。

**peng 现状**：无 postmortem/；但 commit 信息极详尽（中文，含根因/改动/测试用例数，如 bc5c7bd）且回归测试按事务号命名（`tests/unit/test_taskNNNN_*.py`，132 文件）——事实上承担部分复盘职能但**不可被 agent 检索复用**；无技能自动提取（skill-creator 技能需用户触发）；无长期记忆（事务 context 即席）；无编程基准评测；debug-peng 技能是"调自身状态"的入口。

**落地步骤**：
1. 建 `docs/postmortem/` 目录与 `bin/postmortem` 子命令（`generate <task_id>`：从事务 output/commit/checklist 生成四段式报告；`check`：当前事务开始前 grep postmortem 标题+关键词，命中则在首轮 history 注入相关报告摘要——对应"调研前必查"）。写进 system_prompt 注意事项一条。
2. 报告生成用小模型（thinking disabled），prompt 固定四段（What happened/Cause/Fix/Checks），Checks 必须列测试文件名。
3. skill-extraction 简化版：`report` 工具成功后，若本事务工具调用数≥20 且 use_small_model 可用，异步分析"是否值得沉淀为技能"，产出 `skills/<name>/SKILL.md` 草稿写入 `.peng/suggested_skills/`，用户 WebUI 一键采纳。
4. 性能基线：借鉴"先建基线再优化"方法论——peng 可写 `tests/perf/test_tool_engine_baseline.py`（pytest-benchmark）锁定 run_stream 每轮开销、check_progress 开销、_save_history 开销。
5. 风险：postmortem 生成有 token 成本——仅对 failed/cancelled 或用户标记的事务生成；注入前摘要≤1500 字符防污染。

---

## 四、P2 建议：工程健壮性细节

### 4.1 同文件 read-modify-write 串行化锁（fileLock）

**alma 做法**（tools/fileLock.ts，edit.ts:108/244、write.ts 接入）：模型 routinely 在一个并行批次里对同一文件发多个 Edit，每个读文件 await 后写回全文——无队列则交错、最后写入者获胜、**静默丢弃其他编辑而全部调用报成功**。`withFileLock(resolvedPath, fn)`：`tails: Map<path, Promise>`，`run = previous.then(fn, fn)`（前次成败都继续），`tail = run.catch(()=>undefined)` 供链式，完成后 `tails.get(path)===tail` 则删键——极简正确的按路径串行化。

**peng 现状**：`_execute_tools_parallel`（tool_engine.py:9134）asyncio.gather 并行执行同批工具（仅 wait 延后串行）；Edit/Write/Read 的 `execute` 均为"读→内存改→写回"，**全程无 asyncio.Lock**——同批次多 Edit 同文件存在交错风险（与 alma 解决的 PM 同类问题）。

**落地步骤**：新建 `src/peng/common/file_lock.py`（`asyncio.Lock` 按resolved path 字典，与 alma 同语义）；在 `_execute_tools_parallel` 中对 `write/edit/line_edit` 三类工具按 `os.path.realpath(args["filePath"])` 分组，同组串行、跨组并行。风险：无——锁粒度为单文件单批次。

### 4.2 工具结果密钥脱敏（secretRedaction）

**alma 做法**（tools/secretRedaction.ts）："要求模型不重复 API key"是错误层——模型决定说什么时 key 已在 transcript/DB/用户贴的 bug 报告里（用户排障读 `~/.config/alma/mcp.json` 把 GitHub PAT 与 Brave key 直接带进对话）。工具结果到达模型前剥离凭据，密钥形状（sk-/ghp_/xox./AKIA/AIza/PEM）匹配。

**peng 现状**：无（tools/*.py 与 tool_engine 均无 secret/redact 逻辑）。

**落地步骤**：`ToolRegistry.execute` 返回前过 `redact_secrets(text)`（正则集：sk-xxx、ghp_、xox.-、AKIA、AIza、PEM 块、`api_key[:=]\s*\S+`、Bearer token），命中替换为 `[REDACTED:<type>]` 并在 DualOutput.display 保留原文落盘（本地可查）。风险：误伤示例代码中的占位 key——只替换高置信形状。

### 4.3 web 工具 SSRF 防护（webGuard）

**alma 做法**（tools/webGuard.ts，Go 端看连接真实去向，双端共享 testdata）：web 工具永不请求 Alma 自身服务器（API 对本机所有程序开放含密钥）或链路本地地址 169.254（云机凭据）；页面不能重定向到本机/内网（三类拒绝文案 WEB_OWN/WEB_META/WEB_REDIRECT）；开发服务器/内网页面按自身地址可开。

**peng 现状**：WebFetchTool/WebSearchTool 无地址防护。

**落地步骤**：`WebFetchTool.execute` 解析目标 URL，拒绝 `127.0.0.0/8、localhost、169.254.0.0/16、::1、fc00::/7` 与本机 webui 端口；跟随重定向后复检。风险：peng 本身是本地工具，用户可能合法访问内网——加 `llm.web_allow_private=false` 配置逃生舱。

### 4.4 bash 命令风险分级（bash-analyzer）

**alma 做法**：tool-model 评低/中风险命令无卡直跑；本地危险规则、模型评"高"、**所有 fallback**（无 tool model/超时/不可读回复）仍问（`askOnlyForHighRisk`）。

**peng 现状**：`auto_mode` 全开或全关，无命令级风险分级。

**落地步骤**：`BashTool` 执行前本地正则规则（rm -rf /、mkfs、dd of=/dev/、> /etc/、curl|sh、sudo）命中→要求 purpose 说明或 auto_mode 下拒绝；可选小模型评级。风险：规则误伤——只拦截灾难级。

### 4.5 技能 frontmatter 容错

**alma**：frontmatter-repair.ts——纯值含 ": " 的 YAML 加引号按作者意图读（人手写、alma 自己的技能提取也曾写出 #730）。
**peng**：`_parse_frontmatter`（loader.py:264）简单正则不依赖 pyyaml。
**落地**：解析失败时尝试加引号重解析，仍失败则技能跳过并 output 一行警告（当前静默？需核）。

### 4.6 辅助调用的 token 用量单列（usage-tracking）

**alma**：无自有 chat message 的调用（tool model 标题/摘要/工具搜索/记忆、异模型子代理）曾不出现在用量页→中间件 tap provider 结果写 `aux_usage_records`。
**peng**：`_total_input_hit_tokens` 等累计与 `_cost_breakdown` 按 provider 分，但小模型/辅助调用（assistant_prompt、task_manager_prompt、未来 tool-model）是否单列待确认。
**落地**：`update_usage` 加 `aux: bool` 参数，`_cost_breakdown[provider]["aux_cost"]` 单列，report 费用行显示"辅助 N 元"。peng 费用公式（tool_engine.py:2103-2106：cached×hit价+uncached×miss价+completion×out价，`_validate_task_cost` 校验 breakdown 与 total 偏差）口径正确，无 alma PM-683"缓存 token 算两遍钱"问题——保持。

### 4.7 流式重试的进度恢复（retryResume）

**alma**：可重试错误（STREAM_INACTIVITY_TIMEOUT/429/5xx）不回滚进行中 assistant 消息（仅 LLM_EMPTY_STREAM 丢弃）；曾缺"读"侧——prompt 数组在生成闭包前构建一次→每次重试重发裸 user 消息，turn 进行 40 分钟后超时从 `ls` 冷重启。
**peng**：`_stream_kept_breaker_wait` 断流保留响应机制（已接收内容保留重发，熔断限频）——能力等价。**保留**。

### 4.8 其他可参考的 alma 小机制

| 机制 | alma 位置 | 要点 | peng 现状 |
| --- | --- | --- | --- |
| 控制指令送达确认 | acp-turn-guard.ts / PM-456 | "Stop 就是 stop"：ACP doStream 无视 abortSignal→显示 Stopped 而 agent 继续跑 30 分钟；ESC 停止需读状态行核验 | `_kill_process(kill_tree=True)` 杀进程树，确定性优于 alma 经 ACP 的 stop |
| Stop 须终止 agent 启动的命令 | acp-turn-processes.ts | session/cancel 结束 codex 回合但其启动的 `sleep 30` 继续睡满 | kill_tree=True 覆盖 |
| 输出预算首尾 clip + 如实声明 | tools/outputBudget.ts | benchmark 一任务第 27 步 prompt 842k token，"不是失败，是读自己的 scrollback 耗光时钟"；首尾保留且**截断必须声明——被 clip 却自称完整是假回执** | truncate_output 前N行+落盘+路径提示，等价 |
| 溢出可寻址读取 | tools/overflowStore.ts | 压缩丢弃的尾部溢出到内容寻址文件，压缩标记放路径→Read offset/limit 或 grep 切片，避免重抓/重跑 | DualOutput 全文落盘 tool-results/+末尾 ID，等价 |
| 完整性回执核验 | PM-228 cleanToolResult | 二次清理改变输出则 Complete 置 false/Truncated 置 true，已有不完整标志绝不反向恢复 | 精简时清除多模态 part，正确 |
| 带图工具结果每轮重放，坏 base64 会让 provider 拒绝整个线程后续请求 | modelMessageSanitizer.ts | 最后防线清洗器剥离坏图 | 无等价——建议 to_api_format 前校验 image_url base64 合法性 |
| 工具 part 无结果时如实结算 | toolPartSettlement.ts | 曾把"没收到结果"结算为 output:''（用户看 11 个空 Bash 不知跑没跑） | 工具异常返回"工具执行失败: {e}"字符串，等价 |
| 空子代理结果描述 | emptySubagentResult.ts | "Task completed successfully."比没有更糟 | report 门禁要求 summary，子事务空 report 由验收子事务把关 |
| 严格 OpenAI 兼容端点拒绝 cache_control | cacheControlFallback.ts | 4xx body 点名字段→同请求去标记重发一次并记住端点（过去只能全局 env） | peng 无 cache_control 注入，不涉及（见第五章） |
| generateText 被中继回 SSE 流 | streaming-fallback.ts | 后台任务（标题/记忆/摘要）整体失败"Invalid JSON response"→解析 SSE 为文本 | peng 流式为主，不涉及 |
| 一 provider 多 key | multi-key-fetch.ts | `sk-a,sk-b` 有序列表，按模型族 401/403 时按序试并记住 model→key | provider_balance 多 API 轮询+空闲度账本，更强 |
| macOS 受保护目录首次 open 不返回 | folder-answers.ts | 后台 server 无人应答权限询问→4 读线程全卡死 | Linux 为主，不涉及 |
| 幂等请求 | idempotent-requests.ts | 手机断连重发同 X-Alma-Idempotency-Key 只跑一次 | 消息树天然幂等 |
| 客户端发送去重 | send-dedupe.ts | (thread, optimisticId) 只取一次，回显慢 15s 重发不重复跑 | 消息链模型无此问题 |
| 流看门狗不猜模型 | stream-idle-timeout.ts | 统一 4× 基础，不按模型 id 猜是否思考 | timeout_read 等配置，设计上不猜 |
| 思考块签名账本 | thinkingBinding.ts | Anthropic 思考签名绑定/失效，Go/Node 双端账本合并 | _provider_preserve_thinking/thinking_persistence 按 provider 处理，等价 |
| 上下文窗口声明 ≠ 实际 | contextLimits.ts / PM 0.0.964 | 插件目录声明 1.38M 实际 1.1M→压缩只能在失败后发生 | compact_threshold 按 provider 配置，无 catalog 风险 |
| 重放预算 | acp-replay-budget.ts | ACP 新会话把整线程扁平化成单 user prompt 超窗 | restart 清上下文重建，无全量重放 |
| origin 防护 | origin-guard.ts | 网页不得访问本地 API（CSRF），Go/Node 双端一致 | webui auth 模块 |

---

## 五、专项：alma 如何保障缓存命中率（风主要求）

背景：DeepSeek/GLM/Claude 等均支持前缀缓存——请求前缀与上次完全一致时，命中部分按缓存价计费且首 token 延迟大幅降低。peng 费用公式 `cost = cached×price_hit + uncached×price_miss + completion×price_out`（tool_engine.py:2103-2106）口径正确（无 alma PM-683 的"缓存 token 付两遍"问题），但**命中率本身没有任何保障机制**，完全依赖"消息序列持久化逐字节稳定"这一隐含前提。alma 把缓存当前缀稳定性问题系统化处理，有 8 项显式机制：

### 5.1 显式缓存标记按 provider 注入（applyCaching / buildSystemWithCacheControl）

- `PROMPT_CACHE_PROVIDER_OPTIONS`（server.ts:2007）：anthropic/openrouter→`cacheControl:{type:'ephemeral'}`、bedrock→`cachePoint`、openaiCompatible→`cache_control`、copilot 专用字段；`ALMA_NO_OPENAI_CACHE_CONTROL=1` 逃生舱（严格 OpenAI 兼容端点如 Fireworks 拒绝 "Extra inputs are not permitted, field: messages[].cache_control"，且这些 provider 通常有自动服务端前缀缓存，标记多余）。
- `applyCaching(modelMessages, providerType)`（server.ts:2055，参照 opencode transform.ts）：前 2 条 system 消息 + **最后 2 条非 system 消息**标 cache_control（deepMerge 进 providerOptions；anthropic/bedrock 用 message 级，其余 content 级）。
- **关键细节**：system 必须以 `SystemModelMessage[]` 传入 `streamText` 而非纯字符串——纯字符串时 AI SDK 创建 system 消息**不带 providerOptions**，Anthropic 等永不在系统提示词上收到 cache_control（server.ts:2185 注释）。仅 anthropic/bedrock 支持多段 system（其他 provider 拆多段产生连续 `{"role":"system"}` 被拒），但所有 provider 都获缓存 providerOptions。
- `cacheControlFallback.ts`：带标记的请求失败且 4xx body 点名该字段（Magpie 后 Mistral 422 "messages[0].system.cache_control — Extra inputs are not permitted"）→ 同请求去标记重发一次，**并记住该端点**（过去只能全局环境变量）。
- 日志：`[PromptCache] Applied cache markers for ${providerType} provider (system: N part(s), messages: last 2 marked)`。

### 5.2 工具列表前缀稳定（turnSettingsInheritance）

工具位于提示词缓存前缀**最前端**。渲染器每条消息带工具选择/MCP/effort/fast mode，但服务端自启的 turn（后台任务完成 resume、steering follow-up、/loop 迭代、/goal 开 turn）不带这些设置→只剩常驻工具→发送**不同的工具列表**→整个对话重写缓存而非命中（server.ts:28262 "misses the whole prompt cache"）。修复：`lastInteractiveTurnSettings` Map 记录每线程最后交互 turn 的设置，自启 turn 经 `inheritTurnSettings` 继承；重启后回退线程保存的 tools 选择。配合 2.1 的 `activeToolSet` 不变量（wire 永远小集合且常驻工具不丢），工具列表在事务生命周期内单调稳定。

### 5.3 线程分叉逐字节回放继承缓存（turnContext）

每 turn 的上下文（检索记忆、`[Context: …]` 日期/MEMORY.md/日记/activity）是模型当时所见的一部分→**保存并在后续每次请求逐字节回放**。曾只注入最新 user 消息、旧消息从 DB 重建不带→每 turn 历史都变→缓存前缀止于上一条 user 消息，长工具循环后 provider 回溯够不到更早缓存点→长线程每 turn 重付全部历史（Discord: Margma）。分叉 side chat/branch 时复制消息逐条带 turnContext 回放，分支历史=源历史→缓存继承；同时复制 reasoningEffort/fastMode/**skillIds**（技能是系统提示词一部分，不同集合会 miss 源线程缓存，Discord: Kayphoon）。

### 5.4 动态内容追加在静态尾部之后，system 主体保持 static

- `assembleBasePrompt`（turn-prompt.ts:376）是 `BasePromptFacts` 的纯函数，Go 孪生同事实必产同文本，共享 golden 文件双端钉死（server-go/internal/turnprompt/testdata/golden.json）——**提示词基线不漂移**是缓存命中的前提。
- 动态上下文（activity 摘要/个性化提示）**前缀到最后一条 user 消息**（dynamicContext），不动 system prompt（server.ts:30908 "keeping the system prompt cache intact"）；"Your Retrievable Context" 指引块设计为 static，Activity Recorder 启用时追加自己的段落不重复。
- 时间线索（日期/时区）放在**动态部分**而非 system 头部，避免每天首请求全量 miss。

### 5.5 通知与注入不改写历史（threadNotice）

`alma thread notify` 通知作为**独立 user 角色消息**让模型读取，绝不作为前一条回复的附加文本（曾破坏缓存，threadNotice.ts）；system 角色条目不再插入数组（AI SDK v7 拒绝 system 在数组内，且中途插 system 会使后续全部前缀失效）。

### 5.6 压缩与清理的缓存感知

- `tool-output-clearing.ts`：清理边界 `toolOutputsClearedThrough` 存 user 行 metadata，**后续每次请求发相同的一行注释**（而非每次重新决定清哪些）→ prompt cache 保持直到下一次压缩；`compaction-view.ts` 作为"存储行→LLM 所见"的唯一规则书，四处调用点曾各带手抄副本漂移（PM-143 教训 3）。
- `compact_by_id` 等价原则在 peng 已有：非 force 限最近 N 批（保护前缀缓存），force 无视但使前缀缓存失效（工具描述已注明）。
- PM-412：live-only 压缩在停止/错误/steer 路径未持久化→下条消息从 DB 读回整回合原始内容（60%→400%）——**压缩结果必须落盘，否则下次请求前缀与模型所见不一致，既 miss 又超限**。

### 5.7 缓存用量口径正确（PM-683 教训）

alma 存 `inputTokens`=请求全部（含缓存读写），而 `calculateCost` 约定 inputTokens 只含未命中→缓存部分按输入价+缓存价付两遍（100 万输入 90 万缓存：应 0.38 实显 2.18，用量页比服务商后台高很多）。修复 `calculateCostOfTotals` 先减缓存再套公式；"同一轮在两个地方看到两个价钱没有人比过"。**peng 已正确**：`cached_tokens` 单列计价，`_validate_task_cost` 校验 breakdown 与 total 偏差（manager.py:841）——此条无需改动，列出供对照。

### 5.8 面向 peng 的缓存保障建议

peng 现状：无显式 cache_control 标记（依赖 DeepSeek/GLM 自动前缀缓存）；工具列表每轮全量但**固定**（天然稳定，反而无 alma 的继承问题）；history 每迭代 `_save_history` 序列化到 task.context（5166），重启/恢复逐字节回放——基础好。缺口与建议：

1. **显式标记**（P1）：`GLMClient` 按 provider 类型注入缓存标记——支持 `cache_control` 的 provider（Anthropic 兼容端点、智谱部分模型）在 system（或 `system_prompt_as_user=on` 时的首条 user）与最后 2 条消息打 ephemeral 标记；带 `ALMA_NO_OPENAI_CACHE_CONTROL` 等价的 `llm.cache_control=false` 逃生舱；遇 4xx 点名字段的错误自动去标记重发并按 provider 记忆。
2. **前缀稳定性自检**（P1）：`TokenMonitor`/`throughput_tracker` 记录每轮 `cached_tokens/prompt_tokens` 比率；同一事务连续 2 轮比率骤降（如 <30% 且 prompt_tokens 未增 30% 以上）→ output 打一行 `[CacheMiss]` 诊断（并列出本轮前缀变化原因候选：工具列表变/system 重渲染/历史重写）。这相当于把 alma 的隐含不变量变成**可观测告警**，比 alma 更进一步。
3. **动态注入位置审计**（P0，零成本）：核对 peng 所有 `history.add_user`/`add_system` 路径——pua_text/compact 提醒/info 注入/workdir 冲突警告均在**消息尾部**追加（缓存友好，已正确）；但 `_prepare_prompt` 中 skills discovery 提示词与 task_prompt 拼接顺序、`system_prompt_as_user=on` 模式下首条 user 是否含动态内容（日期/nest 名），需保证**首次之后不再变化**。审计项：同一事务 resume 后 system 是否逐字节相同（strip 掉任务 context 后比较）。
4. **工具列表稳定**（配合 2.1）：引入 activeToolSet 时，active 集合只在事务首轮确定、后续轮次单调不减（新激活工具追加到定义列表末尾而非重排序），保证 tools schema 前缀稳定。
5. **压缩落盘一致性**（配合 3.1）：任何引擎级压缩/截短结果必须同步写回 task.context 后再发下一请求（peng 的 `_save_history` 时机在迭代边界，天然满足；若实现回合中途压缩需注意 PM-412 教训）。
6. 风险：显式标记对不支持的中转/网关可能 4xx——所以第 1 条必须与自动回退同时落地；DeepSeek 自动缓存无需标记，标记仅对 Anthropic 形态端点有意义。

---

## 六、peng 相对 alma 的独有优势（必须保留，勿在优化中丢失）

优化是取长补短而非照搬。以下 peng 机制在 alma 中无等价物或明显更强，是 peng 的立身之本：

| peng 机制 | 源码位置 | 说明 | alma 对应 |
| --- | --- | --- | --- |
| **消息树/事务树分离 + 回复链** | message/database.py、task/database.py（PostgreSQL） | 消息与事务解耦，树状结构天然支持分支对话、一消息一事务、幂等（无需 alma 的 send-dedupe/idempotent-requests） | 线性 thread + side chat 分支 |
| **nest 远程开发** | nest/local.py、bridge.py、cli.py、server.py | 多远端协作，工具经协议转发到远端 nest 执行，`@nest=wsl` 标签 | herdr/computers（hc mesh），思路相近但 peng 更轻 |
| **功能性 @tag** | task_manager/@max/@think/@timer/@wait/@mcp/@workdir/@🐥 | 一条消息内声明上下文上限/思考档/定时重启/依赖/MCP 服务/工作目录/API，**声明式而非 UI 操作** | 部分（/goal、/loop、Settings），无统一 tag 语法 |
| **checklist = 落盘交接文档 + progress 门禁** | tools/task.py ChecklistTool/ReportTool | 短期记忆不依赖压缩；report 需 progress=100 + daemon 清理；restart 后模型重读需求+checklist 即可续跑 | todos 进程内存（PM-357 根因④）、Active work 机制后来补 |
| **迭代级回滚快照 R\<n\>** | tool_engine.py:5187 `_create_iteration_backup`、service/tool_backup.py | 每轮 git 快照+history+checklist+外部文件基线，sha256 指纹去重，output 中回滚超链接，任意迭代可回滚 | 无等价物（worktree 粒度） |
| **compact 精确寻址** | tools/compact.py、tool_engine.py compact_by_id(1001)/compact_by_ts(1132) | 按工具结果 4 位 ID 或消息时间戳+部位精简，窗口语义保护前缀缓存，迭代窗口限制（最近 3 次/预期节省>60K 放宽 8 次/总迭代<16 不限） | 仅整体压缩，无手动精简单条 |
| **崩溃自恢复与心跳** | task/heartbeat_monitor.py、interrupt_monitor.py | 300s 心跳超时检测、`_find_interrupted_message_to_resume`、依赖就绪自动启动 | retryResume（重试恢复）、stream 看门狗 |
| **info 注入机制** | tools/task.py InfoTool、tool_engine `_get_task_info` | 父→子/用户→事务的运行期指示，感叹号紧急打断（思考流+bash 进程），运行状态门禁 | steering 队列（更强，但需 UI 侧配合）、taskOutput steer |
| **工作目录冲突警告** | tool_engine.py:4437 `_check_workdir_conflicts` | 同 nest+workdir 的多个根事务互相注入警告 | fileLock 解决的是文件级，无事务级冲突感知 |
| **多 API 轮询 + 限流熔断 + 配额恢复时刻** | llm/client.py、provider_balance.py、rate_gate.py、tool_engine.py:7224 | provider 空闲度账本、同优先级轮换、跨进程限流闸门、429 区分临时限流/配额耗尽（parse_quota_reset_time 权威头）、provider 熔断 | multi-key-fetch（同 provider 多 key 顺序试）、retry-classify（分类+Retry-After 上限 60s） |
| **prefill 心跳保护** | llm/prefill_tracker.py | 本地模型长上下文 prefill 期间持续刷心跳防误杀（#1819/#1864） | 无（云端模型 prefill 短） |
| **异步流内容退化检测** | tool_engine.py:2416 `_StreamContentChecker`（#3166） | 后台线程检测重复词/短语/相似行/符号输出，不拖慢主流 | 无（靠结构约束） |
| **双通道输出** | tools/base.py DualOutput | summary 进上下文、display 全文落盘 tool-results/ | outputBudget/overflowStore（目标同，peng 更简单） |
| **提示词模板配置化 + usage/success 统计** | config/prompts.jsonp（4 模板，含 use_small_model/usage_count/success_rate/changelog） | 模板版本化 | turn-prompt golden 测试（更强的防漂移） |
| **"检测→干预"提示配置化** | config/peng.json llm.prompts 节（事务#4371 迁移） | pua_text/overthinking_warning/dead_loop_hints/context_too_large/confirmation_request 等 20+ 提示文本可热改 | 硬编码在 ts 中 |
| **费用口径** | tool_engine.py:2052-2106 | cached/uncached/completion 分别计价，breakdown 校验 | 曾付两遍（PM-683） |
| **task-master 对抗模式** | skills/task-master/SKILL.md | 执行者 vs 审核监督者轮替 | race 阵型（审查官选最优），思路相近 |
| **commit 信息即复盘** | git log（根因/改动/测试用例数） | 每条提交自带根因分析 | postmortem 目录（可检索，peng 缺） |

---

## 七、实施路线图（按投入产出排序）

| 优先级 | 项 | 预估工作量 | 依赖 | 预期收益 |
| --- | --- | --- | --- | --- |
| **P0-1** | 2.6 系统提示词行为规范（6 条）+ golden 回归 | 0.5 天 | 无 | 交互简洁、禁止空承诺、按原文验收——风主感知的"智能"最直接来源 |
| **P0-2** | 2.5 中途指示显性化（感叹号约定提示 + 工具批次内检查） | 0.5 天 | 无 | 补齐 alma 感知缺陷，peng 反超 |
| **P0-3** | 3.2 max_iterations 改 300（硬上限 + 达上限 checklist→restart 自愈，~~budget_note 注入~~已撤销） | 0.5 天 | 无 | 死循环硬上限（当前 65536 形同虚设） |
| **P0-4** | 5.8-3 前缀稳定性审计（零代码，核对注入路径） | 0.5 天 | 无 | 确认缓存命中率不被隐性破坏 |
| **P0-5** | 2.4 announced_next_step 检测 + finish_reason=length 续跑 | 1 天 | 无 | 消除"说好的然后没下文" |
| **P1-1** | 2.2 tool_repair（heal_tool_input + resolve_tool_name） | 1 天 | 无 | 弱模型省一个往返/次，死循环减少 |
| ~~P1-2~~ | ~~2.3 小模型调用 thinking disabled（模板级配置）~~ ❌ 风主否定已回滚：peng 无小模型分析调用层 | — | — | — |
| **P1-3** | 4.1 fileLock（同文件 edit/write 串行化） | 0.5 天 | 无 | 消除并行批次静默丢编辑 |
| **P1-4** | 5.8-1/2 显式缓存标记 + 命中率告警 | 1.5 天 | P0-4 | Anthropic 形态端点成本/延迟下降；miss 可诊断 |
| **P1-5** | 3.3-1/2 Report evidence 结构化 + 子事务预算 | 1.5 天 | 无 | 验收可信、预算熔断 |
| **P1-6** | 3.1-1/2/4 压缩骨架化 checklist + 自动压缩兜底 + 硬事实保护 | 3 天 | 无 | 长事务不丢任务/不丢硬事实 |
| **P2-1** | 2.1 activeToolSet + tool_search（含不变量测试） | 3 天 | P1-4 | 工具定义 token 下降，为缓存稳定打基础 |
| **P2-2** | 3.4 postmortem 目录 + `postmortem generate/check` | 2 天 | 无 | 知识可检索复用 |
| **P2-3** | 4.2 secretRedaction / 4.3 webGuard / 4.4 bash 风险分级 | 2 天 | 无 | 安全底线 |
| **P2-4** | 3.4-3 技能自动提取草稿 | 1 天 | 小模型 | 自进化 |
| **P2-5** | 3.1-3 工具输出清理建议 / 3.3-4 dead ends 账本 / 3.4-4 性能基线 | 2 天 | 无 | 上下文卫生、防重复试错 |

**不建议照搬的 alma 做法**（与 peng 架构冲突或收益低）：
- Vercel AI SDK 依赖链与 Node/Go 双端逐字节镜像——peng 单语言 Python 无此需求。
- pre-turn-analysis 的 tool-model 预选——peng 无"工具目录过大"问题（23 个），且会增加首 token 前延迟；待 2.1 落地后按需评估。
- Legion/Swarm 的战棋/阵型抽象——peng 子事务树 + worktree 已够用；借鉴其 **预算熔断、debrief、lessons 注入** 三个机制即可（已并入 3.3）。
- memory-service 向量长期记忆——peng 定位是开发助手，事务 checklist + postmortem 已覆盖"跨任务记忆"；若未来需要，再评估 SQLite-vec 方案。
- rearview/support-bot/persona 等人格与足迹功能——与编程任务流程无关。

---

## 八、总结

alma 与 peng 解决同一类问题的哲学差异可归纳为三句话：

1. **alma 把"不能信任模型"落实为宿主侧结构**：工具上线由 activeToolSet 不变量保证、畸形调用由 schema 自修复、完成由独立评估器判定、验收由代码按合同计算 verdict、压缩骨架与硬事实由代码保证、autopilot 的 Scope Guard/Baseline/Keep-Undo 全部服务端确定性执行。peng 则更多依赖"检测到异常后干预提示"与"技能文字约定"，体系完备但**触发在事后**（token 已烧）。
2. **peng 把"状态即数据"做得更彻底**：消息树/事务树/checklist/R\<n\> 快照/compact 精确寻址/迭代级回滚——一切可回滚、可审计、可手工修复、重启可恢复；alma 的 thread metadata + Go/Node 双端一致是另一种实现，成本更高（server.ts 47695 行 + 大量 golden 测试）。
3. **alma 的知识沉淀是机器可读的闭环**（postmortem 自动生成 → 调研前必查 → CI 检查回归 → 自动修复 PR），peng 的 commit 信息与事务号测试是人可读的闭环，缺"agent 自己读自己伤疤"的一环。

风主感知的三点 alma 优点与一点缺点，对应根因分别是：**工具调用效率高** ← activeToolSet 分层 + toolCallRepair 自修复 + 分析型调用关思考（2.1/2.2/2.3）；**交互智能简洁** ← turn-prompt 行为规范（先一句确认、禁止空承诺、主动汇报、按原文验收、失败两次就换）+ 工具组摘要（2.6）；**几乎没有雷霆思考/死循环** ← 步数硬上限 100 + 子代理预算自知 + announced/goal 续跑判定 + 分析型调用关思考，是**结构约束**而非检测（2.3/2.4/3.2）；**难以插入中间指示** ← 恰是 peng 的强项（info 注入 + 感叹号紧急打断），只需显性化约定与细化迭代边界粒度即可反超（2.5）。缓存命中率方面，alma 以 8 项显式机制保障前缀稳定，peng 基础（持久化逐字节回放、工具列表固定、动态注入在尾部）良好但缺显式标记与可观测告警（第五章）。

按第七章路线图，P0 五项（约 3 天）即可覆盖风主关注的大部分感知差异；P1 六项（约 8 天）补齐结构约束与证据验收；P2 五项（约 10 天）完成知识闭环与安全底线。全部建议均贴合 peng 现有架构（纯 Python、消息树/事务树、checklist 路线），不引入 alma 的技术栈依赖。

---

## 九、实施记录（子事务A）

> ⚠️ 本记录中 §2.3（小模型 thinking disabled）已被风主#17937 否定并回滚（444f0c7），见 §2.3 顶部说明。其余项（行为规范/感叹号/cache_control/cache_miss/审计）保留。

事务#4481（worktree `peng_refine1_a`，分支基于 main 0d05c01）实施 §2.6 / §2.3 / §2.5 / §5.8-1 / §5.8-2，并完成 §5.8-3 前缀稳定性审计。域范围：提示词/配置/客户端。

### 9.1 改动清单

| 条目 | 文件 / 函数 | 改动 |
|---|---|---|
| §2.6 | `config/prompts.jsonp` system_prompt | "注意事项"节后新增"## 交互行为规范"6 条（先一句确认再调工具 / 禁止纯文本承诺后停止 / 里程碑主动汇报 / 按任务原文验收 / 结果先写盘再改进 / 失败两次就换）；既有准则全部保留 |
| §2.6 | `tests/unit/test_prompt_behavior_rules.py`（新） | golden 式快照：断言 6 条关键短语 + 旧准则未删 + 感叹号约定存在（3 用例） |
| §2.5(a) | `config/prompts.jsonp` system_prompt 注意事项 | 加一条：收到新回复/info 按指示调整；感叹号开头（! / ！）= 紧急打断 |
| §2.5(b) | `skills/task-master/SKILL.md` | info 用法处补一句：感叹号开头可立即打断子事务思考流与运行中 bash |
| §2.3 | `config/prompts.jsonp` assistant_prompt / task_manager_prompt | 模板对象各加 `"thinking": "disabled"`（version 未变，字段为增量） |
| §2.3 | `src/peng/llm/client.py` `resolve_small_model_thinking()`（新，纯函数） | `llm.small_model_thinking`（默认 auto）=auto 时读模板 thinking 字段，非 auto 时直接覆盖；非法值忽略并 warning；无模板/无字段返回 None |
| §2.3 | `src/peng/llm/client.py` `chat_stream` | `thinking_mode is None`（无 @think 显式覆盖）时用上述函数结果替换 `effective_thinking`，走既有档位→provider 参数分支（与 `_parse_think_override` 同一套档位） |
| §2.3 | `src/peng/config/loader.py` `LLMConfig` | 加 `small_model_thinking: str = "auto"`（允许的最小改动；**无 prompts 模板 dataclass**——prompts.jsonp 由 agent.py `_prepare_prompt` 直接 json.load，无需兼容字段） |
| §2.3 | `config/peng.json` llm 节 | `"small_model_thinking": "auto"` |
| §2.3 | `tests/unit/test_small_model_thinking.py`（新） | 7 用例：auto 取模板 / 显式覆盖 / 非法值 / 无字段 / 未知模板 |
| §5.8-1 | `src/peng/llm/client.py` `apply_cache_control()` / `strip_cache_control()`（新，纯函数） | enabled 且 provider 类型在 providers 列表时，对 system（`system_prompt_as_user=on` 时首条 user）+ 最后 2 条消息打标记；anthropic_like/bedrock 消息级（cache_control / cachePoint），openai_compatible content 级；深拷贝不改原消息；disabled 返回同一对象 |
| §5.8-1 | `src/peng/llm/client.py` `chat_stream` | payload 构建前应用标记；`_sse_reader` 内 4xx 且响应体点名标记字段 → 记入 `_cache_control_blocked`（进程内按类型记忆）→ 去标记重发一次 |
| §5.8-1 | `src/peng/config/loader.py` `LLMConfig.cache_control: dict` / `ProviderConfig.cache_type: str` | 默认空 dict / 空串 = 完全关闭 |
| §5.8-1 | `config/peng.json` llm 节 | `"cache_control": {"enabled": false, "providers": [], "marker": {"type": "ephemeral"}}` |
| §5.8-1 | `tests/unit/test_cache_control.py`（新） | 7 用例：disabled 返回同对象且逐字节相同 / provider 不在列表 / 标记位置（system+末 2 条，首 user 模式）/ bedrock cachePoint / openai content 级 / strip 还原 |
| §5.8-2 | `src/peng/llm/client.py` `extract_cached_tokens()` / `check_cache_miss()`（新，纯函数） | 缓存字段口径与 `tool_engine._update_token_usage` 一致（DeepSeek prompt_cache_hit_tokens / OpenAI prompt_tokens_details.cached_tokens / 通用 cached_tokens、cache_hit_tokens）；按 task 记忆上一轮 (prompt, cached)；连续 2 轮 ratio<0.3 且 prompt 环比未增 ≥30% → `logger.warning("[CacheMiss] task#N ratio=… prompt=…")`，仅日志不注入上下文 |
| §5.8-2 | `src/peng/llm/client.py` `chat_stream` finish_reason 块 | 调用 `check_cache_miss(task_id, current_usage)` |
| §5.8-2 | `tests/unit/test_cache_miss_monitor.py`（新） | 10 用例：三种 usage 格式 / 每轮返回比率 / 连续两轮低比率告警 / prompt 增长 ≥30% 不告警 / 前轮高比率不告警 / 多事务独立 |

### 9.2 测试与静态检查

- 新增 4 个测试文件共 27 用例，全部通过；`pytest tests/unit -q` 全量通过（见 report）。
- ruff：改动文件告警集合与基线（git stash 对比）**完全一致**，零新增。
- mypy（client.py + loader.py 两文件同口径对比）：唯一差异为既有 `no-redef` 告警的行号偏移，**零新增**。

### 9.3 §5.8-3 前缀稳定性审计结论（只审计，未改 tool_engine）

1. **动态注入全部在消息尾部**：`MessageHistory.add_user`（tool_engine.py:685）只有 append 路径（同迭代合并到末条 user，或新 append），无任何头部/中间 insert。全部 27 处 `history.add_user(...)` 调用点（pua_text 8912、compact/overthinking 干预 8047-8281、info 注入 8884、workdir 冲突警告 8622、nest_workdir_info 4630、工具阻塞/空参数提示 8281/8375、thinking_only_reminder 5162 等）均经由该方法 → 缓存友好，**结论：已正确**。
2. **system 拼接顺序稳定**：`_prepare_prompt`（agent.py:488）顺序固定为 `AGENTS.md(或 prompts.jsonp system_prompt) → skills discovery → task_prompt → 工作目录 AGENTS.md`，各段均为静态文本（skills discovery 由 SkillLoader 的 name+description 列表生成，事务生命周期内不变）。`add_system`（on 模式）累积到首条 user 且设 `_user_merge_floor=1` 防被合并。
3. **resume 逐字节回放**：`run_stream` 中 `from_str(context)` 成功则**跳过 `_prepare_prompt`**（agent.py:638 注释"恢复成功，跳过_prepare_prompt"），系统提示词直接从 task.context 恢复 → 同一事务 resume 后前缀逐字节相同。`from_api_format` 恢复 user 消息时 `add_timestamp=False`，不会二次加戳改写历史。
4. **首条 user 不含日期/nest 等易变内容**：`system_prompt_as_user=on` 下首条 user = 纯静态系统提示词；`nest_workdir_info`（含 task_id/nest/workdir/platform）由 `_get_task_info` 经 `add_user` 注入在**尾部**且仅在首次或 nest/workdir 变化时注入，带时间戳并随 context 持久化。时间戳仅出现在尾部新增消息，符合 §5.4"时间线索放动态部分"。
5. **发现的前缀不稳定点（列为后续事项，本次不改）**：
   - **resume 后 nest_workdir_info 可能重复注入一次**：`_last_injected_nest` 是引擎实例内存状态，resume 新进程后为空，而 `_get_task_info` 在非 fresh-start 路径仍会执行 → 在尾部再追加一条相同 nest_workdir_info。发生在尾部不破坏前缀缓存，但产生一条冗余消息（token 浪费极少）。后续可改为"恢复路径检查 history 中已含 `[事务#N工作nest：` 标记则跳过"。
   - **to_api_format 的 copy 模式每次序列化重渲染首条 user**：内容取自 `_system_message.content`，resume 后 `_system_message` 为空（from_api_format 去重）→ copy 模式下 resume 后首条 user 副本消失，与首次请求形态不同（首条由 system+user 变为仅 system）。当前部署为 on 模式不受影响；若切 copy 模式需注意。
   - **工具列表固定**：peng 每轮全量发送固定 tools schema（refine1 §5.8 已述），无 alma 的 turnSettings 继承问题；引入 activeToolSet（§2.1）时须保证单调追加（§5.8-4），由子事务 C 处理。

### 9.4 未做事项及原因

- §2.5-2 迭代边界粒度细化（工具批次内每工具完成后检查 `_has_pending_interrupts`）：属 tool_engine，子事务 B 独占，未改。
- §2.5-3 长思考软打断（`llm.steer_after_seconds`）：默认关闭项，需求未列入本事务清单，未实施。
- §2.3 推理等级分层（按模型推断 low/high/max）：需求仅要求 thinking 档位映射，未扩展。
- `task msg`/`info` 命令帮助与 WebUI 输入框占位提示（§2.5-1 其余两处）：`src/peng/tools/task.py` 属子事务 C 独占（tools/），WebUI 不在域内，未改。
---

## 十、实施记录（子事务B）

> ⚠️ 本记录中 §3.2-2（budget_note/critical 周期性催促）已被风主#17937 否定并回滚（444f0c7）；达上限处理改为 checklist→`task restart` 自愈 + 宽限 + pause 兜底，见 §3.2 顶部说明。其余项（max_iterations=300/@max 覆盖/同批去重/announced_next_step/finish_reason=length 续跑/迭代边界细化）保留。

事务#4482（worktree `peng_refine1_b`，分支基于 main 0d05c01）实施 §3.2-1 / §3.2-2 / §3.2-3 / §2.4-1 / §2.4-2 / §2.5-2。域范围：工具引擎（tool_engine.py）+ 配置（loader.py / peng.json llm 节）。

### 10.1 改动清单

| 条目 | 文件 / 函数 | 改动 |
|---|---|---|
| §3.2-1 | `config/loader.py` LLMConfig.max_iterations；`config/peng.json` | dataclass 默认 100→300；peng.json 显式 65536→300。@max 类标签/task 属性/构造参数覆盖路径不变（优先级：参数>配置） |
| §3.2-2 | `tool_engine.py` 主循环迭代计数处（PUA 注入附近） | 每 10 轮注入 `iteration_budget_note`（{iteration}/{max_iterations}/{remaining}）；≥0.8×max 改每 3 轮注入 `iteration_budget_critical`（收尾催促：checklist→report）。达上限：第一次注入收尾提示+宽限迭代（模型落地 checklist/report），第二次插入 pause 控制+exit_control=pause（可恢复），不再直接结束。原 `iteration_limit_warning` 键保留兼容（未删），不再使用 |
| §3.2-3 | `tool_engine.py` `_execute_tools_parallel` + 新增 `_dedup_copy_result` | 执行前按 (tool_name, 规范化 args_json) 分组，每组只执行第一个，其余下标回填同一结果（DualOutput 用 dataclasses.replace 拷贝避免共享可变 attachments），回显标注"[去重:与第 i 个调用相同]"；wait 工具不参与去重 |
| §2.4-1 | 新建 `src/peng/llm/announced_next_step.py` 纯函数 `_announced_next_step(text)`；`tool_engine.py` 主循环 should_complete 后集成 | 冒号结尾/最后子句匹配中英文"宣布行动"正则（我这就/让我/马上/let me/I'll/going to + 动作词）命中；排除条件性提议（如果/是否/if/whether/would you/should I/want me）与收尾语（先到这/盯着/等你/goodbye/that's all）。命中且连续<4（`llm.max_announced_continues` 可配置）注入 `announced_next_step_nudge` 续跑；tool_calls 时重置计数；控制信号待处理时不续（steering 优先） |
| §2.4-2 | `tool_engine.py` chunk 循环捕获 `chunk.finish_reason`；主循环 should_complete 后集成 | finish_reason=length（输出被 max_tokens 截断）视为未完成，注入 `turn_unfinished_continue` 续跑；同一回合最多 3 次（`_turn_unfinished_continues`），超限插入 pause 控制并写明原因（可恢复）；正常完成（stop/end_turn）重置计数。client.py StreamChunk 已透传 finish_reason（GLM 流式可得），无需 client.py 配合 |
| §2.5-2 | `tool_engine.py` `_execute_tools_parallel` 新增 `_execute_tool_checked` 包装；`_has_pending_interrupts` 对 `_task_id` getattr 防御 | 每个工具完成后（而非整批后）调用一次 `_has_pending_interrupts`（仅控制信号路径，不打断思考流）；检测到中断时本批剩余工具照常执行，结束后由迭代边界自然注入。与事务#3166 的 0.5s 节流兼容——节流窗口内复用缓存结果，不增加 DB 查询频率超过节流窗口。wait 工具同样适用 |

### 10.2 新增配置键

- `llm.max_iterations`：300（默认值，loader.py dataclass + peng.json）
- `llm.max_announced_continues`：4（宣布续跑连续命中上限）
- `llm.prompts.iteration_budget_note`：每 10 轮预算提示（{iteration}/{max_iterations}/{remaining}）
- `llm.prompts.iteration_budget_critical`：≥0.8×max 收尾催促（checklist→report）
- `llm.prompts.announced_next_step_nudge`：宣布下一步未执行 nudge
- `llm.prompts.turn_unfinished_continue`：回合未完成续跑提示
- `llm.prompts.iteration_exhausted`：文本更新反映 pause 行为（键名保留兼容）

### 10.3 测试

新增 4 个测试文件，共 54 用例全过：
- `tests/unit/test_task4372_dedup.py`（5）：重复只执行一次/非重复不受影响/wait 不去重/DualOutput 拷贝独立/三重去重
- `tests/unit/test_task4372_announced_next_step.py`（42）：中英文正反例（宣布命中/条件提议不触发/收尾语不触发/冒号结尾/纯陈述不触发/上限常量）
- `tests/unit/test_task4372_unfinished.py`（4）：length/残缺/正常完成三态+提示键+StreamChunk 透传
- `tests/unit/test_task4372_iteration_boundary.py`（3）：每工具后检查/节流不破坏/wait 也检查

全量 `pytest tests/unit`：2418 passed，29 failed + 10 errors 均为基线 0d05c01 预存（经临时 worktree 核验，与本事务改动无关）。ruff/mypy 无新增告警。

### 10.4 未做事项及原因

- §2.4-2 "tool_calls 残缺（有 call 无 result，含 cutOffTool 形态）"：peng 架构中工具由引擎执行、所有 tool_call 必产生 tool_result（异常转错误消息），该残缺形态仅控制信号取消批次时出现，已由既有 CONTROL 路径处理；finish_reason=length 为主要可检测信号，已实现。cutOffTool 为 alma 特有概念，peng 无对应形态。
- §3.2-2 子事务默认 max_iterations=150（refine1 §3.2 落地步骤2）：需求清单未列入本事务，且子事务 max_iterations 由父事务创建时传入（task 属性覆盖路径），未在引擎域内硬编码。
- §2.5-2 "普通未读消息"路径：`_has_pending_interrupts` 仅检测控制信号（既有语义，普通消息由迭代边界 `_get_unread_reply`/`_get_task_info` 注入）；本条细化的是控制信号在工具执行间隙的响应粒度，普通消息仍由迭代边界处理（符合"不打断思考流"约束）。


## 十一、实施记录（子事务C）

> 事务#4483（父事务#4372），worktree `peng_refine1_c`（基于 main 0d05c01），分支未合并。
> 本节记录 P1 中"新模块域"三项：§4.1 文件锁、§2.2 工具调用自修复、§4.2 密钥脱敏。
> 规范：新模块纯函数优先、零 I/O 依赖（便于单测）；中文 docstring 含 🔧 事务#4372 标注；
> ruff line-length 100、mypy strict（新模块零错误，改动文件不新增）。

### 11.1 §4.1 同文件 read-modify-write 串行化锁

**新增** `src/peng/common/file_lock.py`（77 行）：

| 函数 | 说明 |
| --- | --- |
| `with_file_lock(resolved_path, fn) -> T` | 在文件级串行化锁保护下执行异步 `fn`；同文件按到达顺序串行、跨文件并行；`fn` 成功或抛异常都释放锁（`async with` 等价 finally），排队中的后续调用照常执行（对应 alma `run = previous.then(fn, fn)`） |
| `lock_key(path) -> str` | 锁表键归一化：`os.path.realpath(abspath(expanduser(path)))`——`/a/./b`、`/a/x/../b`、相对路径、符号链接同键；不存在的路径也能归一化（Write 首次新建同样串行） |
| `get_lock(path) -> asyncio.Lock` | 取/建锁；锁表为 `WeakValueDictionary[str, asyncio.Lock]`——无任何协程持有时条目自动回收，长会话不随编辑过的文件数泄漏 |
| `clear_locks()` | 仅供测试隔离 |

**接线** `src/peng/tools/file.py`：三个本地执行入口把"读 → 内存改 → 写回"整体拆成 `_*_under_lock` 协程并包进 `with_file_lock(str(path), ...)`：

| 工具 | 入口（路径解析 + 存在性检查） | 锁内协程（读→改→写） |
| --- | --- | --- |
| `EditTool` | `_execute_local_edit` | `_edit_under_lock` |
| `WriteTool` | `_execute_local_write` | `_write_under_lock` |
| `LineEditTool` | `_execute_local` | `_line_edit_under_lock` |

选择在 `_execute_local_*` 接线而非 `execute`：execute 中三条分支（`resolve_local_data_path` 命中 / nest 失败回退 / 无 client 的 local nest）都汇聚到它，一处覆盖全部本地路径。`ReadTool` 只读不加锁。**nest 远程路径**（`_execute_via_nest`）由 nest 服务端执行读写，本地锁无法也不应跨进程串行——未做（见 11.5）。

**与第七章落地步骤的差异**：原文建议在 `_execute_tools_parallel` 按工具类型分组同组串行——该文件由子事务B 独占且"在引擎层分组"只保护单批次，锁放在工具层则对所有调用路径（引擎、WebUI、测试直调）都生效，且锁粒度更细（同文件串行、不同文件并行天然成立，无需分组）。语义与 alma 一致（alma 也在 edit.ts/write.ts 工具内接入）。

**测试** `tests/unit/test_common/test_file_lock.py` 15 用例：同文件到达序严格串行、不同文件并行（慢 fn 不阻塞快 fn）、异常释放锁且不阻塞排队者、realpath/符号链接/相对路径归一化、不存在的路径稳定键、同路径同锁对象、锁表 GC；工具层：**并发 10 个 Edit 同一文件（不同锚点）全部生效零丢失**、5 文件并发互不阻塞、Edit 失败不毒化锁、Edit+LineEdit 混合并发两者都生效、Edit 后 Write 整体覆盖按序、8 个并发 Write 无交错碎片。

### 11.2 §2.2 工具调用确定性自修复

**新增** `src/peng/llm/tool_repair.py`（约 370 行，纯函数、零 I/O）：

| 函数 | 说明 |
| --- | --- |
| `heal_tool_input(schema, raw_input, tool_name="", heal_defaults=None) -> HealResult{input, changed, notes}` | 不改入参，返回修复后的 dict 与逐条 notes。① **数字字符串→数字**：仅 schema `type` 为 integer/number 且可无损转换（`"50"`、`"+7"`、`"1e3"`→1000）；`"1.5"`（integer）、`" 50 "`、`"1_000"`、`"0x10"`、`nan`/`inf`/`"1e400"` 一律不修；type=string 的参数再像数字也不动；非 schema 属性的键不动。② **参数名别名**：仅当错误键**不是** schema 属性且候选**是**——先归一化键匹配（`file_path`/`filepath`→`filePath`），再查 `KEY_ALIASES`（`path/file/filename/targetfile/targetpath/target_file…`→`filePath`，规范名经归一化映射到 schema 实际声明的属性名）；候选已在入参中时不覆盖（正确名优先）；完全未知的键原样保留；语义不唯一的短词别名（old/new/all/to/from）故意不收录。规则①②串联：改名后的键再做数字修复。③ **必填字段安全默认值**：仅 `heal_defaults` 显式配置（`{"工具名|*": {参数: 默认值}}`，工具名覆盖 `*`）且字段在 `required` 中而入参缺失时补入；非 required 字段不补，已有值不覆盖。 |
| `resolve_tool_name(requested, available) -> str \| None` | 四级：精确 → 归一化键（`READ`/`line-edit`/`websearch`）→ 别名表 `TOOL_NAME_ALIASES`（`read_file`→read、`run_command`→bash、`ripgrep`→grep…，目标必须已注册）→ 命名空间剥离（`: . / __` 取最后一段）后**递归**重走四级（≤4 层）。归一化后匹配到多个候选视为不可确定返回 None；裸 `search`（grep 还是 web_search？）故意不收录。 |
| `repair_json_arguments(raw) -> dict \| None` | 保守修复坏 JSON：只做 markdown 围栏、尾逗号、字符串外 Python 字面量（True/False/None）三类确定性修复；截断/单引号不猜（自动闭合会静默丢参数），修不好返回 None。 |

**配置** `config/peng.json` 新增 `tools.heal_defaults: {}`（默认空=不补任何默认值）；`src/peng/config/loader.py` `ToolsConfig` 增加 `heal_defaults: dict[str, dict[str, Any]]` 类型化字段——pydantic 默认 `extra=ignore`，不加字段则配置被**静默丢弃**。

**接线** `src/peng/tools/registry.py`：
- `execute(name, arguments)`：别名表（`_aliases`）未命中时调用 `resolve_tool_name(name, list(_tools))`，命中则 `logger.info("🔧 工具名自修复: X → Y")`；仍找不到抛原 `ToolNotFoundError`。
- 取到 tool 后 `_heal_arguments(primary, tool, arguments)`：`heal_tool_input(tool.parameters, arguments, primary, heal_defaults=_get_heal_defaults())`，`changed` 时 `logger.info("🔧 工具参数自修复 [tool]: notes")`；heal 任何异常退回原参数，绝不阻断执行。heal 在执行前、无独立"参数校验"步骤可依赖，故直接置于 `tool.execute(**arguments)` 之前。
- `tool_repair` 为**函数内延迟导入**：`peng/llm/__init__.py` 重导入 agent→client→tool_engine→registry，模块级反向导入会循环。

**tool_engine 接线建议（子事务B/父事务完成，本事务未改该文件）**：
- `_execute_tool`（tool_engine.py:9287）：L9305 `name, arguments = self._get_tool_call_name_and_args(tool_call)` 之后、L9309 `rejected = check_args_too_long(...)` 之前，调用 `resolve_tool_name(name, list(self.tools._tools.keys()))` 回写 `name`；引擎层回写后 registry 层的 resolve 变成空操作（两级冗余无害）。
- 同位置用 `self._lookup_tool(name).parameters` 调 `heal_tool_input`，`changed` 时 `self._replace_tool_call_args(tool_call, result.input)`（L9404，已存在，会同步历史 assistant 消息中的 tool_call 参数，避免"历史里是坏参数、执行的是修好的"不一致）并 `logger.info`。
- `_get_tool_call_name_and_args`（L9354）：L9363 `json.loads(raw)` 失败时目前返回 `{}`——可在 except 分支先试 `repair_json_arguments(raw)`。

**测试** `tests/unit/test_llm/test_tool_repair.py` 68 用例：数字无损 5 例/不可无损 10 例、number 类型小数与整数、string 类型不动、非字符串值不动、未知键数字不动；别名归一化/别名表 5 变体/正确名优先/**Grep 真实 path 不误伤**/候选非 schema 不改/未知键保留/两规则串联；默认值 7 例（无表不补、工具表、`*` 表、覆盖优先、非 required 不补、已有值不覆盖、他工具表不生效）；纯函数性质；resolve 四级+递归+歧义+无分隔符不无限递归；JSON 修复 6 例+不可修 7 例；registry 接线 6 例（heal 先于 execute、无改动无日志、execute 内 resolve、既有别名 cmd 不变、未知工具仍抛、默认表为空）。

### 11.3 §4.2 工具结果密钥脱敏

**新增** `src/peng/common/secret_redaction.py`（约 150 行，纯函数、零 I/O）：

| 函数 | 说明 |
| --- | --- |
| `redact_secrets(text) -> (text, count)` | 高置信形状命中替换为 `[REDACTED:<type>]`，返回替换次数。形状：`sk-[base62]{20,}`（兼容 `sk-proj-` 中段连字符）、`gh[pousr]_[A-Za-z0-9]{30,}`、`xox[baprs]-[A-Za-z0-9-]{10,}`、`AKIA[0-9A-Z]{16}`、`AIza[0-9A-Za-z_-]{30,}`、PEM 私钥块（`-----BEGIN (RSA\|EC\|OPENSSH\|DSA\|ENCRYPTED )?PRIVATE KEY-----`…`END` 整体算 1 次）、键值对 `(api_key\|apikey\|access_token\|auth_token\|token\|secret\|client_secret\|password)\s*[:=]\s*['"]?[A-Za-z0-9_\-.]{16,}`（只替换值，保留键名与分隔符）、`Bearer\s+[b64token]{20,}`（保留 `Bearer ` 字样）。幂等；None→空串；非 str 按 `str()`。 |
| `redact_mapping / redact_sequence` | dict/list 字符串值递归脱敏（键名不动）。 |
| `contains_secrets(text)` | 快速判定。 |

**误伤控制**：`sk-xxxx`、`sk-proj-xxxx…`（太短）、`YOUR_API_KEY`、`<your-key>`、`${OPENAI_API_KEY}`、`ghp_`（空）、`xoxb-xxxx-xxxx`、`AIza`+短、`api_key: YOUR_API_KEY`、`password: hunter2`、`Bearer xxxxxx`、公钥证书块、含空格/尖括号/斜杠的值均不命中（长度/字符集不满足）；全 `x` 占位串在形状上与真实 key 不可区分，按设计脱敏（安全优先，占位被脱敏对阅读无损）。

**接线** `src/peng/tools/registry.py` `_redact_result(result)`（`execute` 中 `tool.execute` 返回后、截断前）：
- `DualOutput`：只脱敏 `summary`；**`display` 为 None 时先把原文 summary 存入 display**——保证"全文落盘保留原文（本地可查）"，且随后 `_check_and_truncate_dual_output` 的 `display or truncated_summary` 回退不会把脱敏文当原文。
- `str`：直接脱敏；`dict/list`：递归脱敏（随后 `_check_and_truncate_result` 转 JSON）；其他类型不动。
- 异常路径 `工具执行失败: {e}`：异常消息可能回显含密钥的命令/参数，同样脱敏。
- 命中时 `logger.info("🔧 工具结果脱敏 N 处密钥")`。

**测试** `tests/unit/test_common/test_secret_redaction.py` 74 用例：各形状命中（OpenAI 含 `sk-proj-`、GitHub 5 前缀、Slack 5 前缀、AWS、Google、PEM 5 种前缀整体替换、键值对 10 种键名含大小写/连字符/等号/引号、Bearer 含小写）、多命中计数；占位不命中 18 例 + 边界（sk 恰 20 命中/19 不命中、ghp 29 不命中）、普通代码不改、含空格/尖括号/斜杠值不命中；幂等/None/非 str/unicode/嵌套 mapping+sequence；registry 接线 9 例：**summary 脱敏 + display 保留原文**、display=None 回填原文、str/dict/list/异常消息脱敏、干净结果无日志、None 透传。

### 11.4 验收数据

| 项 | 结果 |
| --- | --- |
| 全量 `tests/unit`（`PYTHONPATH=src`，`-n auto`） | **2521 passed / 29 failed / 10 errors / 4 skipped**；基线 main 0d05c01 同机同命令：2364 passed / 29 failed / 10 errors。**失败集合逐条 diff 完全一致（39 条）→ 零新增回归**；新增 157 用例 = 2521 − 2364。基线预存失败：`test_task3414_workdir_history_style` 13、`test_checklist_tool` 5、`test_task3836_memory_guard_restart` 5+10 errors、`test_empty_response_and_report` 3、`test_task2885_info_running_gate` 1、`test_task2289_stream_kept_breaker` 1、`test_multimodal` 1（依赖事务上下文/环境，与本事务无关） |
| ruff | 三个新模块 + 三个新测试文件 **零错误**（已 `ruff format`）；`registry.py` 9 = 基线 9、`file.py` 10 → 9（修掉导入排序 I001，余为既有 camelCase 参数名 N803/N806，与工具公开 API 绑定） |
| mypy strict | 三个新模块 **零错误**；`registry.py` 29 = 基线 29（既有未注解方法），`file.py` 无新增 |
| 独占约束 | 未触碰 `tool_engine.py` / `client.py` / `prompts.jsonp` / `agent.py`；额外改动 `config/loader.py`（ToolsConfig 加类型化字段，否则 peng.json 配置被静默丢弃）与 `config/peng.json`（加 `tools.heal_defaults`） |

### 11.5 未做事项 / 后续建议

1. **nest 远程路径无本地锁**：`_execute_via_nest` 由 nest 服务端执行读写，本地 `asyncio.Lock` 无法跨进程串行。若需覆盖，应在 nest 服务端的 edit/write 实现同样语义的按路径锁（或由 nest 客户端对同一路径排队）。
2. **tool_engine 接线**（见 11.2）：`_execute_tool` 内 resolve + heal + `_replace_tool_call_args` 回写历史，以及 `_get_tool_call_name_and_args` 的 `repair_json_arguments` 回退——由子事务B/父事务完成。
3. **heal 规则未扩展到布尔**：`replaceAll: "true"` 这类字符串布尔同样确定性可修，但需求明确只列三类，未擅自扩展；如需可在 `heal_tool_input` 加 type=boolean 分支（"true"/"false" 小写无损）。
4. **脱敏未覆盖工具入参日志**：`registry._format_arguments` 若 `_show_tool_output=True` 会把参数打到终端；参数本身（如 bash 命令里的 token）不属于"工具结果"，未动。
5. **display 原文落盘路径**：本事务只保证 `DualOutput.display` 携带原文；是否真正写入磁盘由 tool_engine/历史层（子事务A/B）决定，建议验收时确认 `display` 非空时确实落盘。
6. 默认值表 `tools.heal_defaults` 当前为空——按"凡需猜测一律不修"原则，是否为 Edit 的 `purpose`、Bash 的 `timeout` 等配置默认值由风主决定。
