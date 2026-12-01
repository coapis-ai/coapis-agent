# B 方案执行计划：agentscope-runtime 隔离层（分支 `as2`）

> 拍板日期：2026-12-01 ｜ 分支：`as2`（基线 `main` @ `2f9387d`）
> 目标读者：小蜜蜂 + 执行方
> 本轮性质：**只做计划，代码 0 行改动**

---

## 0. 一句话目标

把全仓对 `agentscope_runtime` 的 62 处 import 收拢到**我们自有的一层适配**里，
让 `agentscope-runtime` 从"必装核心依赖"降为"可卸载的可选依赖"，
从此上游死活都不影响 CoApis，也为将来升 agentscope 2.x 留出唯一可行的落脚点。

**完成定义（DoD）**：容器里 `pip uninstall -y agentscope-runtime` 之后
→ 服务能起、`/api/version` 通、登录通、聊天 SSE 能出字、渠道能收消息；
且 `grep -r agentscope_runtime server/coapis` 只剩 `compat/` 内部兜底。

---

## 1. 实测事实（计划建立在这上面，不是猜的）

### 1.1 依赖现状

| 项 | 实测值 | 来源 |
|---|---|---|
| `agentscope-runtime` | `==1.1.6` **硬依赖**（非 optional） | `server/pyproject.toml:7` |
| 上游状态 | 2026-04-16 后零 release；main 分支已 `[归档中]`，官方推荐迁移 AgentScope 2.x | 2026-12-01 实测 GitHub |
| runtime 包体积 | 291 个 .py / **72,488 行** | 容器内实测 |
| 我们真正 import 到的模块 | **6 个**（见 1.2） | AST 扫描 |
| mcp 冲突来源 | `browser-use==0.11.6` 要 `mcp>=2.3.0`，`fastmcp 2.14.4` 卡 `mcp<2` | `pip check` |

### 1.2 触点面：44 文件 / 62 import / 6 模块

```
schemas.agent_schemas                        25 files   ← 数据契约（线格式）
schemas.exception                            21 files   ← 异常基座
app（AgentApp）                                1 file     ← 服务外壳
runner（Runner）                                1 file     ← 运行基类
deployers...a2a_protocol_adapter                1 file     ← 死代码（已 disabled）
constant                                        1 file
```

**关键结构性事实（决定工量）**：

1. **21 个文件是"一行异常 import"** —— 绝大多数只是 `ConfigurationException`，机械改指向，风险极低。
2. **18 个文件是渠道**（企微/钉钉/飞书/微信/QQ/Telegram/Discord/Matrix/MQTT/SIP/语音/console/onebot/mattermost/imessage/xiaoyi/钉钉子模块）——
   它们只消费 `agent_schemas` 的 DTO，属"同构机械替换"，可分小批并行。
3. **真正的深耦合只有 3 个点**：
   - `app/runner/runner.py`（3715 行，`class AgentRunner(Runner)`，5 处 import）
   - `app/_app.py`（1104 行，`AgentApp(...)` 建壳、`.run(...)` 起服务）
   - `exceptions.py`（我们整棵异常树的基座 `AppBaseException` 来自 runtime）
4. **Runner 基类出乎意料地薄**：runtime `Runner` 仅 **355 行 / 11 方法**；
   我们只 override 其中 5 个（`__init__/init_handler/query_handler/shutdown_handler/stream_query`），
   从基类继承并实际用到的属性**只有 1 个**（`framework_type`）。→ 吸收成本很低。
5. **A2A/deployers 全仓只有一处，且是死的**：`app/_app.py:284` 的 import + `:303`
   `a2a_config=AgentAppConfig.A2AConfig(enabled=False)  # Disable A2A protocol adapter (not needed for CoApis)`。
   → **直接删，不需要适配层**。（更正：此前我按折叠输出"记得"有个 `cloud_pg_migrations.py` 也用它，全树 grep 证实该文件不存在。）
6. `agents/acp/server.py` 的 `AgentCapabilities` 来自 `acp.schema`，**与 runtime 无关**，不在本计划范围。

### 1.3 已有先例（不用发明新工艺）

仓内已经存在"把上游实现搬进自己家"的成熟做法，B 就是把这套路数推广完：
`app/runner/_compat.py`(408 行) · `app/runner/_image_config.py` · `app/runner/_task_data.py` · `app/runner/stream_bridges.py`(350 行，7 条渠道桥)

### 1.4 上轮口径更正

上一轮我说"18 个 runtime 子模块 / 44 文件"。文件数 44 正确，**模块数实测是 6 个**，
不是 18。工量结论因此比上轮乐观（见 §4）。

---

## 2. 隔离层长什么样

新增一个包，它是**唯一**允许 `import agentscope_runtime` 的地方：

```
server/coapis/compat/
  __init__.py        # 对外再导出：schemas / exceptions / runner / app
  schemas.py         # 自有 DTO（先 re-export runtime，再逐类替换为自有实现）
  exceptions.py      # 自有异常树（过渡期双基座，见 D1）
  runner.py          # 自有 Runner 基类（吸收 runtime 355 行）
  app.py             # 自有服务壳（见 D2）
  _vendor/           # 从 runtime 搬进来的原始实现（含来源版本戳 1.1.6）
```

业务侧最终形态：`from coapis.compat import TextContent, AppBaseException, ...`
—— 业务代码里**再也看不见** `agentscope_runtime` 这个词。

---

## 3. 批次排期

> 每批一个 commit，落在 `as2`；任一批验收不过 → **只回滚该批**，不波及其他。
> B3 内部再按"一个类一 commit"切，出问题能二分。

| 批 | 内容 | 改动文件 | 工量 | 风险 | 验收尺子 |
|---|---|---|---|---|---|
| **B0** | 骨架 + **金样基线** + 边界守卫 | 新建 `compat/*`；`tests/test_compat_boundary.py` | 0.5d | 零 | ①金样能从 dev 复现 ②守卫测试列出 44 文件白名单并通过 |
| **B1** | 异常树搬家 | `exceptions.py` + 21 个文件各 1 行 | 1d | 低 | ①36 处 `except AppBaseException` 行为不变 ②新增"runtime 侧抛异常仍被我方捕获"的反证用例 ③全量测试绿 |
| **B2** | Runner 基类吸收 | `compat/runner.py`(新) + `app/runner/runner.py` | 1d | 中 | ①AgentRunner 单测绿 ②dev 真流量跑通一轮（含进化钩子、会话落盘）③生命周期 `__aenter__/__aexit__` 正常退出无残留 |
| **B3** | **schemas 线格式 vendoring** | 25 文件（runner + 18 渠道 + renderer + session/acp/workspace/sip） | 2.5~3d | **高** | ①金样逐字节 diff = **0** ②企微/钉钉/web 各真跑 1 轮 ③前端不改一行仍能渲染 ④全量测试绿 |
| **B4** | AgentApp 外壳 + 删死 A2A | `app/_app.py`（1 文件） | 0.5d | 中 | ①`grep a2a_protocol_adapter` = 0 ②dev 起服务：`/api/version`+登录+聊天 SSE 全通 |
| **B5** | 边界封闭 | 守卫测试转硬失败；`server/pyproject.toml` 降级依赖 | 0.5d | 低 | ①`grep -r agentscope_runtime server/coapis` 命中只在 `compat/` ②**容器内卸载 runtime 后服务仍起**（DoD 达成） |

**合计 ≈ 6 ~ 6.5 人日**（单人，含 dev 重建与真流量验证；比上轮估的 1~2 周略乐观，因为实测确认 Runner 基类很薄、A2A 可整块删）。

### 为什么是这个顺序

B1 → B2 挑的是**最独立、最便宜**的两块（异常 1 行/文件、Runner 基类 355 行），
用来把"搬家 + 守卫 + 验收"这套工艺先跑熟；工艺可信了才动 B3 这块 25 文件的主战场；
B4 只有 1 个文件放最后；B5 收口并做 DoD 自证。

### 关键设计（避免踩坑）

- **金样先行**：B0 必须先从 dev 抓一组真实 SSE 事件 payload
  （含 text / file / image / data / 错误事件 / 多模态），存 `tests/fixtures/wire_golden/*.json`。
  B3 换 schema 后唯一的裁判是"逐字节 diff = 0"，**不允许**凭"看着一样"放行。
- **只 vendoring 我们用到的**：runtime `agent_schemas.py` 有 33 类 104 字段（1021 行），
  我们实际引用 18 类；`exception.py` 有 48 类，我们只用 17 类。**不全搬**。
- **禁止顺手重命名/改字段别名**：pydantic 的 `alias / exclude_none / by_alias` 行为会改变
  出线 JSON，前端和渠道就崩。B3 期间只做"搬家"，不做"整理"。
- **守卫测试是防复发的锁**：B5 后任何新代码想直接 `import agentscope_runtime` 会直接测试红，
  这才是"以后再也不会归零"的机制保障。

---

## 4. 与 A / A2 的关系

- **A（停装/隔离 browser-use）**：与 B 正交，但 B 做完后 A 的价值下降——
  runtime 不再是硬依赖后，mcp 2.3 冲突不再卡核心服务。**A 可先行也可并入 B5 一起收**。
- **A2（agentscope 1.0.21 → 2.x 断代）**：**明确不在 B 范围内，且必须等 B 完成**。
  理由：2.x 根本没有 `agentscope_runtime`，届时评估口径从"要不要重写"变成
  "`compat/` 层需要补哪几个 shim"——**这才是一个可测的问题**。
- **agentscope 本体 1.0.21 的私有 API 触点（`_react_agent._MemoryMark`、`_trustcall.DefaultFormatter` 等）不在 B 范围**，
  但 `compat/` 建好后应作为第二批收拢对象（另开计划）。

---

## 5. 风险与回滚

| 风险 | 概率 | 影响 | 处置 |
|---|---|---|---|
| B3 换 schema 后出线 JSON 变化 → 前端/渠道静默错位 | 中 | 高 | 金样 diff=0 硬闸；一类一 commit 可二分 |
| B1 过渡期"runtime 内部抛的异常我方接不住" | 中 | 中 | 双基座方案（D1）+ 反证用例锁死 |
| `as2` 与 `main` 冲突（main 今天刚发 v1.3.9，B3 碰 25 文件） | **高** | 中 | 每日从 main 合一次；B3 期间建议**冻结渠道相关功能开发** |
| 卸载 runtime 后仍有隐性 ImportError | 低 | 中 | B5 的卸载自证是强制步骤，不过线不算完 |
| 验收只测代码通路不测真流量（历史复发问题） | — | 高 | B2/B3/B4 的验收都写死"dev 真流量跑一轮" |

回滚：每批独立 commit 在 `as2`；`as2` 不合 `main` 直到 B5 全绿。失败只 revert 单批。

---

## 6. 需要小蜜蜂拍板（5 点）

- **D1 异常过渡策略**：我们的 `AppBaseException` **双继承** runtime 的基类（过渡期不漏接，B5 撤依赖后退化为单基类）
  —— 还是**包装转译**（在边界处捕获并转成自有异常）？推荐**双继承**（改动小、不漏接）。
- **D2 服务外壳去向**：(a) 自研薄壳替代 AgentApp；(b) 直接原生 FastAPI 化，AgentApp 只当垫片。
  推荐 **(b)** —— 我们本来就是 FastAPI（`_app.py` 里已挂 CORS/uvicorn）。
- **D3 冻结窗口**：B3 要动 18 个渠道文件，这期间渠道相关的功能开发**要不要暂停**？
- **D4 runtime 最终去向**：从硬依赖降为 `optional extra`（保留兼容路径）—— 还是**彻底移除**？
  推荐 extra（留一条回退路）。
- **D5 分支要不要推远端**：`as2` 目前只在本地。要推到 gitee/github 备份，还是等 B5 完成再说？

---

## 7. 验收怎么跑（执行方自查）

```bash
cd /apps/ai/tool-dev/dev-coapis/coapis-agent
# 全量测试（venv 在工作区根，不在仓库根）
<WORKSPACE>/.venv-test/bin/python -m pytest server/tests -q -p no:warnings
# 触点计数（应逐批下降，B5 后为 0）
cd server/coapis && grep -rn "agentscope_runtime" --include=*.py . | wc -l
# 边界守卫
<WORKSPACE>/.venv-test/bin/python -m pytest server/tests/test_compat_boundary.py -q
```
dev 重建与 nginx 重启按 `skills/env_manager/SKILL.md` 规程执行（不在本文档复制坐标）。

---

## 附：44 文件完整清单（AST 实测，非回忆）

```
app/runner/runner.py                  5   runner, agent_schemas, exception
app/channels/xiaoyi/channel.py        4   agent_schemas
app/_app.py                           3   app, a2a(死), exception
app/channels/base.py                  3   agent_schemas
app/channels/feishu/channel.py        3   agent_schemas
app/channels/renderer.py              2   agent_schemas
app/channels/dingtalk/channel.py      2   agent_schemas
app/channels/voice/conversation_relay.py 2 agent_schemas
app/channels/sip/__init__.py          2   constant, agent_schemas
app/runner/utils.py                   2   agent_schemas, exception
exceptions.py                         1   exception
agents/skills_hub.py                  1   exception
agents/workspace.py                   1   agent_schemas
agents/prompt.py                      1   exception
agents/utils/file_handling.py         1   exception
agents/acp/server.py                  1   agent_schemas
cli/providers_cmd.py                  1   exception
cli/channels_cmd.py                   1   exception
config/config.py                      1   exception
providers/retry_chat_model.py         1   exception
providers/provider_manager.py         1   exception
app/multi_agent_manager.py            1   exception
app/channels/{weixin,mqtt,telegram,qq,console,onebot,voice,discord_,imessage,mattermost,wecom,matrix}/channel.py  各 1  agent_schemas
app/channels/dingtalk/{content_utils,handler}.py  各 1  agent_schemas
app/crons/{models,manager}.py         各 1  exception
app/runner/{command_dispatch,session}.py  各 1  exception
app/routers/{skills,messages,providers,skills_stream}.py  各 1  exception
```
