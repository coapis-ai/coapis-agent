# as2 迁移可行性实测纪要（2026-12-01）

> 本文只记录**实测数据**与由此得出的结论。所有数字可用文末命令复现。
> 坐标：分支 `as2`；2.x 靶场容器 `as2-lab`（agentscope 2.0.12 + mcp 2.x）；
> v1 参考 venv `.venv-test`（agentscope 1.0.21）。

## 一、尺子（本轮重建）

`server/scripts/as2_recheck.py` —— 在当前环境实测两把尺，产出 `tmp/as2-recheck/<label>.json`：

- **文件尺**：对 `tech_docs/as2-affected-files.md` 表里的 100 个触点文件逐个 `import`，记 OK/BROKEN 与首个错误；
- **符号尺**：AST 解析 `coapis/compat/__init__.py` 顶层导出（= 我们承诺承接的 v1 接面），逐个断言可解析。

复现命令：

```bash
cd coapis-agent/server && ../../.venv-test/bin/python scripts/as2_recheck.py --label v1
docker exec -w /work/server -e PYTHONPATH=/work/server as2-lab python scripts/as2_recheck.py --label v2
```

## 二、实测结果

| 尺子 | v1 (1.0.21) | v2 (2.0.12) |
| --- | --- | --- |
| 文件尺 100 | OK 93 / BROKEN 7 | **OK 91 / BROKEN 9** |
| compat 出口符号 33 | 33 可解析 | **33 可解析** |

v1 侧 7 个 BROKEN 与本迁移无关（缺渠道可选依赖：dingtalk/matrix/telegram/wecom；acp 上游 API 变更 ×2；browser_use 未装 ×3）。

v2 侧 9 个 BROKEN 明细：

| 文件 | 错误 | 归类 |
| --- | --- | --- |
| agents/react_agent.py | `ReActAgent` 不存在 | **B2 内核** |
| app/runner/runner.py | `ReActAgent` | B2 |
| agents/memory/proactive/proactive_{responder,trigger,utils}.py | `ReActAgent` | B2 |
| agents/mission/mission_runner.py | `stream_printing_messages` | B2 附带（pipeline 接面） |
| agents/acp/{server,tool_adapter}.py | `SetSessionModelResponse` | 既有基线（v1 侧同样失败） |
| app/channels/wecom/channel.py | `aibot` 缺依赖 | 既有基线（v1 侧同样失败） |

结论：**除内核外，其余 91/100 触点已在 2.x 下可导入**，兼容层骨架成立。

## 三、内核断裂的实测证据（v1 → v2 签名对照）

模型：

```
v1  OpenAIChatModel(model_name, api_key, stream, generate_kwargs, ...)
v2  OpenAIChatModel(credential: OpenAICredential, model, parameters, stream,
                    max_retries, retry_delay, context_size, formatter, ...)
v1  ChatModelBase.__call__(messages: list[dict], tools, tool_choice: str, **kwargs)
v2  ChatModelBase.__call__(messages: list[Msg], tools, tool_choice: ToolChoice, **kwargs)
v1  ChatResponse(content, metadata, id, created_at, usage)
v2  ChatResponse(content, is_last, id, metadata, created_at, usage, finishing_reason)
```

块类型：v1 的 `ToolUseBlock` → v2 的 `ToolCallBlock`；新增 `DataBlock`。

工具：

```
v2 Toolkit: add_tool / remove_tool / get_tool / get_tool_schemas / call_tool 全部为协程；
            add_tool 只接受 ToolBase 实例（传普通函数 → AttributeError: 'function' object
            has no attribute 'name'），普通函数需 FunctionTool 包装。
v2 schema: {"type":"function","function":{"name":..}}（多包一层 function）
v1 schema: {"type":"function","name":..}                    （扁平，业务按此读取）
```

基类接缝：

```
v2 Agent(name, system_prompt, model, toolkit, state, react_config, context_config, ...)
  有：reply / _reply / _reply_impl / _reasoning / _reasoning_impl /
      _acting / _acting_impl / compress_context / observe / _split_fault_injection
  无：print / interrupt / state_dict / load_state_dict / register_instance_hook / hooks 注册口
```

尖峰验证（`tmp/_spike_seam.py`）：覆写 `_reasoning`/`_acting`/`_reply` 能被命中，但它们都是
**async generator 且产出 v2 事件流**，与 v1 的「协程返回 `Msg|None`」不同构；实例属性里
没有 `memory`、`formatter`、`max_iters`（v1 有），业务侧对这些有 182/235 处引用。

## 四、由此得出的两条路（成本与风险都已量化）

### 路线 A：把 v1 语义整体搬进 compat（vendoring）
需要在 compat 内自研实现 v1 的 model/formatter/toolkit/agent 四件套，实测源码规模：

| 模块 | v1 源码行数 | 我们实际用到的部分 |
| --- | --- | --- |
| model/ | 4131 | base+openai+anthropic+gemini ≈ 1600 |
| formatter/ | 4049 | 同上 ≈ 1600 |
| tool/ | 2374（toolkit 1684） | 全量 ≈ 1700 |
| agent/ | 2100 | react+base+hooks ≈ 2000 |

合计 **约 7~8K 行进仓库**，且 2.x 在运行时几乎不为我们提供任何能力（消息、模型、工具、
循环全是我们自己的 v1 复刻）。风险点：与 v1 的静默语义分歧（这正是 B1 决策时否决"自己复刻
schema 生成算法"的理由）。收益：依赖表变成 2.x，但功能上等价于仍在跑 1.x。

### 路线 B：把 CoApisAgent 迁到 v2 `Agent` 基类（真用上 2.x 内核）
2.x 提供的是事件流内核（`_reasoning`/`_acting` 为 async generator + middleware/hooks 体系），
与 v1 的「覆写协程 + self.memory + print 流式」不同构。要迁移的是我们业务侧的 12 个覆写接缝
以及围绕 `self.memory`/`print`/`interrupt`/`state_dict`/hooks 的 182+235 处用法，外加 2523 条
测试的回归对齐。真实收益：摆脱已停更的 1.x 线、拿到 2.x 的模型/上下文压缩/MCP 能力。
风险：行为漂移，必须靠黄金样本回放 + 全量回归 + dev 真流量三段验收兜住。

## 五、本轮判断

- 骨架（91/100）已验证，路线 A/B 都以此为前提，不浪费；
- 但「把 7~8K 行 v1 复刻塞进 compat」不叫升级，只是把停更依赖换了个存放位置；
- 真正达到"功能不遗漏 + 依赖真升级"的只有路线 B，工作量和风险集中在内核 12 个接缝与回归验收。

（本轮已完成：尺子脚本重建、9 个残留断点定位、model/toolkit/agent 三处断裂签名实证、
Toolkit 适配层开工。）
