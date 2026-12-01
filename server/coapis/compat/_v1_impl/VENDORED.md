# 内迁的 agentscope 1.0.21 代码

本目录下的 `v1_*.py` 与 `_compat_*.py` 中，标注"来源：agentscope 1.0.21"的文件
来自 [AgentScope](https://github.com/agentscope-ai/agentscope) **Apache License
2.0**，按该许可证允许的方式复制并修改使用。

## 为什么要内迁

agentscope 2.x 删除了 ReAct 内核所依赖的一批 API，实测（隔离环境
`as2-lab`，agentscope 2.0.12）：

| 依赖 | 2.0.12 状态 |
|---|---|
| `agentscope.memory` | **整删** |
| `agentscope.token` | **整删** |
| `agentscope.tracing` | **整删** |
| `agentscope.module` | **整删** |
| `agentscope.agent.ReActAgent` / `AgentBase` / `ReActAgentBase` | **删除**（只剩事件流式 `Agent`） |
| `agentscope.message.ToolUseBlock` / `AudioBlock` / `ImageBlock` / `VideoBlock` | 改名或删除 |
| `agentscope.model` / `tool` / `formatter` / `tts` / `types` | 仍在 ✅ |

2.x 的 `Agent._reasoning` / `_acting` 是 `AsyncGenerator`，而 `CoApisAgent` 的
覆写点是 `await super()._reasoning(...)` 协程契约，且 2.x 无 `print` 钩子。
包装 v2 `Agent` 需要改写 `react_agent.py` 约 600 行覆写体，规模与风险不可控；
因此选择内迁 v1 回环，业务侧只需改一行 import。

## 修改内容（相对上游）

只改 import，不改正文逻辑：

- `..message` → `._compat_message`（块类型两侧通吃）
- `..memory` → `..memory`（compat 出口）
- `..module` / `.._logging` / `.._utils` / `.._utils._common` → `._compat_*`
- `..model` / `..tool` / `..formatter` / `..tts` / `..types` → 直连 v2 真品
- `import sounddevice` → 容错导入（2.x 环境常缺 libportaudio）

## 不许悄悄做的事

`scripts/as2_b2_invariants_check.py` 锁两条不变量：内核不得对内容块做
`isinstance`，不得直连已删/私有的 agentscope 模块。改内核前先跑它。

## 当前接线状态（如实记录）

| 文件 | 是否被引用 |
|---|---|
| `v1_react_agent.py` / `v1_react_agent_base.py` / `v1_agent_base.py` / `v1_agent_meta.py` | ✅ 经 `compat/agent.py` 导出 |
| `v1_memory_base.py` / `v1_lt_memory_base.py` | ✅ 经 `compat/memory.py` v2 分支导出 |
| `v1_memory_inmemory.py` | ⚠️ **预留未接线** —— 2.x 侧 `InMemoryMemory` 目前仍用 `compat/memory.py` 里的纯 Python 实现 `_InMemoryMemoryCompat`（既有测试锁着它的行为）。本文件是上游 1.0.21 `InMemoryMemory` 的原样内迁，留作 B3 做记忆语义逐条对照时的基准；在接进运行时之前不参与任何执行路径。 |

