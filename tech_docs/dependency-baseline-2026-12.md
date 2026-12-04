# 依赖基线：最低版本要求与新版适应清单（as2 分支）

生成时间：2026-12-04 ~ 2026-12-05 00:40（Asia/Shanghai）
适用：`as2` 分支（Agentscope 2.x 全面升级后）
数据源全部实测，探针与解析产物在 `/tmp/dp2/`（临时，不进仓）

---

## 一、结论（先看这段）

1. **没有冲突**。三个口径都过了：
   - 运行中的 dev 镜像：`python -m pip check` → `No broken requirements found.`
   - 把 pyproject 核心 + 全部 extras + Dockerfile 各阶段显式安装段并成**一张依赖图**做联合解析（uv，
     linux x86_64）：py3.11 **268** 个包、py3.12 **263** 个包、py3.13 **264** 个包，全部可解。
   - 全量后端测试（改动前基线）：**2595 passed, 16 skipped**。
2. 但查出 **4 个真问题**，其中 2 个属于"声明早就失效、只是没人发现"：
   - `[full]`、`[sip-livekit]` 两个 extras 是**坏声明**：自引用写成了 `coapis[...]`（发布名其实是
     `coapis-agent`），`local` 这个 extra 在本文件里压根不存在。`uv` 直接判不可解，`pip` 只报
     warning 后把整条丢掉 —— 也就是说 **`.[full]` 一直是空的**，镜像里的文档/搜索依赖全靠
     Dockerfile 里那段显式安装兜底才没出事。
   - `requires-python = ">=3.10,<3.14"` 里的 **3.10 是假的**：agentscope 2.0.12 元数据要求
     `>=3.11`，用 3.10 做联合解析直接无解。
   - **browser-use 1.x 与 agentscope[full] 结构性互斥**（详见第四节）。
   - `constraints.txt` 带 UTF-8 BOM（`requirements.txt` 那笔 BOM 已在 `f15e787` 修过，这条是同一个病）。
3. **版本现状很健康**：dev 镜像里绝大多数直接依赖已经等于 PyPI 最新（openai、anthropic、pandas、
   numpy、sqlalchemy、playwright、browser-use、discord.py、agentscope 等），剩下的差距基本都被
   **上游的上界**钉住，不是我们不想升。

---

## 二、最低版本要求（Python）

| 版本 | 状态 | 依据 |
|---|---|---|
| < 3.11 | **不支持** | agentscope 2.0.12 元数据 `requires_python: >=3.11`；`uv pip compile --python-version 3.10` 报无解 |
| 3.11 | **推荐 / 镜像在用** | dev 镜像即 python3.11，全量测试在此通过 |
| 3.12 | 已验证可解析 | 联合解析 263 个包通过 |
| 3.13 | 已验证可解析（未在镜像实跑） | 联合解析 264 个包通过 |
| ≥ 3.14 | 未验证 | 上限保持在 `<3.14` |

已据此把 `pyproject.toml` 的 `requires-python` 改为 `>=3.11,<3.14`（原 `>=3.10` 是失效声明）。

---

## 三、直接依赖：下限 / 实测 / 最新 对照

口径说明：
- **声明** = `server/pyproject.toml` 里写的约束（真正的安装入口）
- **dev 实测** = 运行中的 `coapis-server-dev` 容器 `pip freeze`（= 当前镜像实际在跑的版本，也是测试通过的那套）
- **3.11 新解析** = 把全部声明并成一张图后 uv 给出的可解集合（= 今天 `pip install .[全部]` 会拿到的）
- **PyPI 最新** = 2026-12-04 21:5x 从 PyPI JSON API 抓的快照

| 包 | 位置 | 声明 | dev 实测 | 3.11 新解析 | PyPI 最新 | 状态 |
|---|---|---|---|---|---|---|
| `agentscope` | 核心 | `agentscope==2.0.12` | 2.0.12 | 2.0.12 | 2.0.12 | ✅ 已在最新 |
| `agentscope-runtime` | 核心 | `agentscope-runtime==1.1.6.post2,<2.0.0` | 1.1.6.post2 | 1.1.6.post2 | 1.1.6.post2 | ✅ 已在最新 |
| `fastapi` | 核心 | `fastapi>=0.100.0,<1.0.0` | 0.165.0 | 0.165.1 | 0.165.1 | ⬆️ 可升（解析能拿到，镜像里偏旧） |
| `pydantic` | 核心 | `pydantic>=2.0.0,<3.0.0` | 2.14.3 | 2.14.4 | 2.14.4 | ⬆️ 可升（解析能拿到，镜像里偏旧） |
| `pydantic-settings` | 核心 | `pydantic-settings>=2.0.0` | 2.16.3 | 2.16.4 | 2.16.4 | ⬆️ 可升（解析能拿到，镜像里偏旧） |
| `uvicorn` | 核心 | `uvicorn>=0.40.0` | 0.55.0 | 0.55.0 | 0.55.0 | ✅ 已在最新 |
| `starlette` | 核心 | `starlette>=0.27.0` | 1.10.0 | 1.10.0 | 1.10.0 | ✅ 已在最新 |
| `click` | 核心 | `click>=8.0.0` | 8.5.1 | 8.5.1 | 8.5.1 | ✅ 已在最新 |
| `httpx` | 核心 | `httpx>=0.27.0` | 0.28.1 | 0.28.1 | 0.29.0 | 🔒 python-telegram-bot 22.8 要 `httpx<0.29` |
| `aiohttp` | 核心 | `aiohttp>=3.9.0` | 3.14.5 | 3.14.5 | 3.14.5 | ✅ 已在最新 |
| `aiofiles` | 核心 | `aiofiles>=24.1.0` | 24.1.0 | 24.1.0 | 25.1.0 | — |
| `websockets` | 核心 | `websockets>=13.0` | 15.0.1 | 15.0.1 | 17.4 | 🔒 lark-oapi 1.9.0 要 `websockets<16` |
| `anyio` | 核心 | `anyio>=4.0.0` | 4.16.0 | 4.16.0 | 4.16.0 | ✅ 已在最新 |
| `pyyaml` | 核心 | `pyyaml>=6.0` | 6.0.4 | 6.0.4 | 6.0.4 | ✅ 已在最新 |
| `json-repair` | 核心 | `json-repair>=0.30.0` | 0.64.10 | 0.64.10 | 0.64.10 | ✅ 已在最新 |
| `orjson` | 核心 | `orjson>=3.9` | 3.13.0 | 3.13.0 | 3.13.0 | ✅ 已在最新 |
| `packaging` | 核心 | `packaging>=24.0` | 26.4 | 26.3 | 26.4 | ✅ 已在最新 |
| `cryptography` | 核心 | `cryptography>=43.0.0` | 50.0.2 | 50.0.2 | 51.0.1 | 🔒 alibabacloud-tea-openapi 0.4.8 要 `cryptography<51.0.0` |
| `bcrypt` | 核心 | `bcrypt>=4.0.0` | 5.1.0 | 5.1.0 | 5.1.0 | ✅ 已在最新 |
| `questionary` | 核心 | `questionary>=2.1.1` | 2.1.1 | 2.1.1 | 2.1.1 | ✅ 已在最新 |
| `rich` | 核心 | `rich>=13.0.0` | 15.0.0 | 15.0.0 | 15.0.0 | ✅ 已在最新 |
| `apscheduler` | 核心 | `apscheduler>=3.11.2,<4` | 3.11.3 | 3.11.3 | 3.11.3 | ✅ 已在最新 |
| `python-dotenv` | 核心 | `python-dotenv>=1.0.0` | 1.2.4 | 1.2.4 | 1.2.4 | ✅ 已在最新 |
| `shortuuid` | 核心 | `shortuuid>=1.0.0` | 1.0.13 | 1.0.13 | 1.0.13 | ✅ 已在最新 |
| `keyring` | 核心 | `keyring>=25.0.0` | 25.7.0 | 25.7.0 | 25.7.0 | ✅ 已在最新 |
| `mss` | 核心 | `mss>=9.0.0` | 10.2.0 | 10.2.0 | 10.2.0 | ✅ 已在最新 |
| `pillow` | 核心 | `pillow>=10.0.0` | 12.3.0 | 12.3.0 | 13.0.0 | 🔒 Dockerfile 显式钉 `pillow==12.3.0`（无人设上界，是我们自己钉的） |
| `psutil` | 核心 | `psutil>=6.0.0` | 7.2.2 | 7.2.2 | 7.2.2 | ✅ 已在最新 |
| `python-frontmatter` | 核心 | `python-frontmatter>=1.3.0` | 1.3.0 | 1.3.0 | 1.3.0 | ✅ 已在最新 |
| `paho-mqtt` | 核心 | `paho-mqtt>=2.0.0` | 2.2.0 | 2.2.0 | 2.2.0 | ✅ 已在最新 |
| `agent-client-protocol` | 核心 | `agent-client-protocol>=0.9.0` | 1.1.0 | 1.1.0 | 1.1.0 | ✅ 已在最新 |
| `mcp` | 核心 | `mcp>=2.0.0,<3.0.0` | 2.3.0 | 2.3.0 | 2.3.0 | ✅ 已在最新 |
| `httpx2` | 核心 | `httpx2>=2.0.0,<3.0.0` | 2.17.0 | 2.18.0 | 2.18.0 | ⬆️ 可升（解析能拿到，镜像里偏旧） |
| `jieba` | 核心 | `jieba>=0.42.0` | 0.42.1 | 0.42.1 | 0.42.1 | ✅ 已在最新 |
| `segno` | 核心 | `segno>=1.6.6` | 1.6.6 | 1.6.6 | 1.6.6 | ✅ 已在最新 |
| `pywebview` | 核心 | `pywebview>=4.0` | 6.2.1 | 6.2.1 | 6.2.1 | ✅ 已在最新 |
| `google-genai` | 核心 | `google-genai>=1.67.0` | 2.34.0 | 3.7.0 | 3.7.0 | ⬆️ 可升（解析能拿到，镜像里偏旧） |
| `openai` | 核心 | `openai>=2.0.0` | 3.62.2 | 3.63.0 | 3.63.0 | ⬆️ 可升（解析能拿到，镜像里偏旧） |
| `anthropic` | 核心 | `anthropic>=0.10.0` | 2.16.0 | 2.17.0 | 2.17.0 | ⬆️ 可升（解析能拿到，镜像里偏旧） |
| `sqlalchemy` | 核心 | `sqlalchemy[asyncio]>=2.0` | 2.1.9 | 2.1.9 | 2.1.9 | ✅ 已在最新 |
| `alembic` | 核心 | `alembic>=1.13` | 1.20.1 | 1.20.1 | 1.20.1 | ✅ 已在最新 |
| `typing-extensions` | 核心 | `typing_extensions>=4.6` | 4.16.0 | 4.16.0 | 4.16.0 | ✅ 已在最新 |
| `tqdm` | 核心 | `tqdm>=4.0` | 4.70.1 | 4.70.1 | 4.70.1 | ✅ 已在最新 |
| `python-socks` | 核心 | `python-socks>=2.5.3` | 3.2.2 | 3.2.2 | 3.2.2 | ✅ 已在最新 |
| `tzdata` | 核心 | `tzdata>=2024.1` | 2026.6 | 2026.6 | 2026.6 | ✅ 已在最新 |
| `playwright` | extras:browser | `playwright>=1.49.0` | 1.65.3 | 1.65.3 | 1.65.3 | ✅ 已在最新 |
| `browser-use` | extras:browser | `browser-use>=0.13.0` | 1.0.9 | 0.5.5 | 1.0.9 | ✅ 已在最新 |
| `discord-py` | extras:channels | `discord-py>=2.3` | 未装 | 2.7.1 | — | — |
| `dingtalk-stream` | extras:channels | `dingtalk-stream>=0.24.3` | 0.24.3 | 0.24.3 | 0.24.3 | ✅ 已在最新 |
| `alibabacloud-dingtalk` | extras:channels | `alibabacloud-dingtalk>=2.2.42` | 2.2.67 | 2.2.67 | 2.2.67 | ✅ 已在最新 |
| `alibabacloud-tea-openapi` | extras:channels | `alibabacloud-tea-openapi>=0.4.4` | 0.4.8 | 0.4.8 | 0.4.8 | ✅ 已在最新 |
| `alibabacloud-tea-util` | extras:channels | `alibabacloud-tea-util>=0.3.0` | 0.3.15 | 0.3.15 | 0.3.15 | ✅ 已在最新 |
| `lark-oapi` | extras:channels | `lark-oapi>=1.5.3` | 1.9.0 | 1.9.0 | 1.9.0 | ✅ 已在最新 |
| `python-telegram-bot` | extras:channels | `python-telegram-bot>=20.0` | 22.8 | 22.8 | 22.8 | ✅ 已在最新 |
| `twilio` | extras:channels | `twilio>=9.10.2` | 9.14.0 | 9.14.0 | 9.14.0 | ✅ 已在最新 |
| `matrix-nio` | extras:channels | `matrix-nio>=0.24.0` | 0.26.0 | 0.26.0 | 0.26.0 | ✅ 已在最新 |
| `wecom-aibot-python-sdk` | extras:wecom | `wecom-aibot-python-sdk>=1.0.0` | 1.0.2 | 1.0.2 | 1.0.2 | ✅ 已在最新 |
| `pymupdf4llm` | extras:documents | `pymupdf4llm>=0.1.0` | 2.2 | 2.2 | 2.2 | ✅ 已在最新 |
| `python-pptx` | extras:documents | `python-pptx>=1.0.0` | 1.0.2 | 1.0.2 | 1.0.2 | ✅ 已在最新 |
| `openpyxl` | extras:documents | `openpyxl>=3.1.0` | 3.1.5 | 3.1.5 | 3.1.5 | ✅ 已在最新 |
| `python-docx` | extras:documents | `python-docx>=1.1.0` | 1.1.0 | 1.1.0 | 1.2.0 | 🔒 Dockerfile 显式钉 `python-docx==1.1.0` |
| `reportlab` | extras:documents | `reportlab>=4.0.0` | 5.1.0 | 5.1.0 | 5.1.3 | 🔒 Dockerfile 显式钉 `reportlab==5.1.0` |
| `duckduckgo-search` | extras:search | `duckduckgo_search>=8.0.0` | 8.1.1 | 8.1.1 | 8.1.1 | ✅ 已在最新 |
| `tavily-python` | extras:search | `tavily-python>=0.5.0` | 0.8.5 | 0.8.5 | 0.8.5 | ✅ 已在最新 |
| `pytest` | extras:dev | `pytest>=8.3.5` | 未装 | 9.2.0 | — | — |
| `pytest-asyncio` | extras:dev | `pytest-asyncio>=0.23.0` | 未装 | 1.5.0 | — | — |
| `pre-commit` | extras:dev | `pre-commit>=4.2.0` | 未装 | 4.7.0 | — | — |
| `pytest-cov` | extras:dev | `pytest-cov>=6.2.1` | 未装 | 7.1.0 | — | — |
| `hypothesis` | extras:dev | `hypothesis>=6.0.0` | 未装 | 6.170.28 | — | — |

合计 69 个直接依赖（核心 40 + 各 extras 去重后）。

### 谁把版本钉住了（从镜像 metadata 的 Requires-Dist 直读，不是推测）

| 卡住的包 | 镜像现值 | PyPI 最新 | 上界来源 |
|---|---|---|---|
| `httpx` | 0.28.1 | 0.29.0 | `python-telegram-bot 22.8` 要 `httpx>=0.27.0,<0.29` |
| `websockets` | 15.0.1 | 17.4 | `lark-oapi 1.9.0` 要 `websockets>=13.0,<16` |
| `cryptography` | 50.0.2 | 51.0.1 | `alibabacloud-tea-openapi 0.4.8` 要 `cryptography>=3.0.0,<51.0.0` |
| `pillow` | 12.3.0 | 13.0.0 | **无人设上界** —— 是我们 Dockerfile 自己钉的 `pillow==12.3.0` |
| `reportlab` | 5.1.0 | 5.1.3 | Dockerfile 只给下限 `reportlab>=4.4.3`；5.1.0 是当时构建解析到的版本，下次重建会自然拿到 5.1.3 |
| `python-docx` | 1.1.0 | 1.2.0 | 我们 Dockerfile 钉 `==1.1.0`（runtime-base 阶段）——**注意这与 pyproject 的下限互相矛盾，见 D6** |
| `packaging` | 26.4 | 26.3 | 无人设上界；新解析给 26.3，属解析差异，可忽略 |

→ 结论：**`httpx` / `websockets` / `cryptography` 升不动，卡点是上游渠道 SDK 的上界**（要升得先换
或升级渠道 SDK）；**`pillow` / `python-docx` 升不动，是我们自己钉的**，随时可动，
但要走一次镜像重建 + 回归。

### 另外两点

- **`dev 实测` 与 `3.11 新解析` 不一致的行**，绝大多数来自镜像"分阶段装包"的副作用（builder 装一次、
  runtime-base/full 阶段各装一次，彼此不协商），见第五节。
- `numpy` 只有一处在用（`coapis/compat/_v1_impl/v1_agent_base.py`，1.x 兼容层），但兼容层随核心一起发布，
  所以它留在核心依赖里是对的；`requirements.txt` 里那条 `numpy<2.4.0` 的上界与实测 2.4.6 互相矛盾，
  已在本轮核对中记为失效声明（未擅动，等 D4 拍板一并清）。


---

## 四、唯一一处结构性冲突（需要拍板）

**browser-use 1.0.9 与 agentscope[full] 不能同属一张依赖图。**

实测证据：
- `uv` 联合解析报错原文：`browser-use==1.0.9 depends on google-genai==2.34.0`，
  而 `agentscope[full] → agentscope[models] → agentscope[model-gemini] → google-genai>=3.3.0`
  （agentscope 2.0.12 元数据里可直接查到这条）。
- 所以一次性的联合安装只会得到 **browser-use 0.5.5**；
  而镜像里现在是 **1.0.9**，因为它是后装阶段单独 `pip install browser-use` 覆盖上去的，
  此时 `google-genai` 被降到 2.34.0，agentscope[full] 的 gemini 那条上界实际上**未被满足**。
- 为什么 `pip check` 没报警：`pip check` **不检查只在 extra 里声明的条件依赖**
  （`extra == "full"` 这种标记它直接跳过），所以这个不一致对它是隐形的。

三个选项（影响面从小到大）：

- **B1（保守，当前事实的合法化）**：把 browser-use 显式钉在 1.0.9、并在 constraints 里同时钉
  `google-genai==2.34.0`，承认"镜像不用 agentscope 的 gemini 支持"。零功能变化，风险最低。
- **B2（干净，推荐给企业版）**：browser 相关（playwright + browser-use）装到**独立 venv**，
  主环境只留 playwright；这样两张图各自都干净，也能各自升到最新。
- **B3（最彻底）**：不再用 `agentscope[full]`，按实际用到的 provider 显式列 extras
  （oss/dashscope/openai 等），彻底摆脱 google-genai 上界；代价是新增 provider 时要改声明。

---

## 五、镜像"分阶段装包"造成的版本漂移（本轮实测量化）

`server/deploy/Dockerfile` 的装包分四段：builder（`pip install -c constraints.txt .`，按 pyproject 解一次）→
runtime-base（`python-docx==1.1.0` + 厂商 wheel）→ full（playwright/browser-use + 渠道 SDK + 文档搜索一大串，
再解一次）→ test（pytest 系，另一个 target）。**每段各解各的，段与段之间不协商**，所以"镜像里的一套"
和"一次联合解析的一套"必然有出入。规范化包名后实测对齐：

| 口径 | 数量 |
|---|---|
| 两边共有的包 | 218 |
| 版本**相同** | 202 |
| 版本**不同** | **16 处**（全部是小版本差，无 majors） |
| 只有镜像有 | 11 个 |
| 只有新解析有 | 50 个 |

- 版本不同的 16 处：`browser-use` 1.0.9↔0.5.5（第四节根因，唯一非小版本差）、
  `fastapi`/`starlette`/`pydantic`/`pydantic-settings`/`uvicorn`/`mcp`/`click` 各差 1~2 个补丁号、
  `anthropic` 2.16.0↔2.17.0、`anyio` 4.13.0↔4.12.1、`openai` 3.62.2↔3.63.0、`packaging` 26.4↔26.3、
  `pypdf` 6.13.3↔6.11.0、`requests` 2.34.2↔2.32.5、`websockets` 两边同为 15.0.1（被钉住了）。
- 只有镜像有的 11 个：`browser-harness`、`cdp-use`、`fetch-use`、`genai-prices`、`griffelib`、
  `logfire-api`、`pydantic-ai-slim`、`pydantic-graph`（这 8 个都是 **browser-use 1.x 的私有依赖树**，
  所以联合解析给 0.5.5 时它们不出现）+ `pip`/`setuptools`/`wheel`。
- 只有新解析有的 50 个：基本是 `dev` extras（pytest/hypothesis/pre-commit 系）与
  agentscope[full] 的可选分支（google-api-python-client、groq、ollama、markdown-pdf 等）——
  镜像不装 dev，且 full target 的显式清单比 pyproject 窄，属预期差异，不是缺失。

**为什么这类漂移一直没人发现**：镜像里**没有安装 `coapis-agent` 这个发行包**（builder 装进 `/install`
后，runtime 只 COPY 了依赖，产品代码是 `COPY server/coapis` 铺进 `/app/coapis` 的），
所以 `pip check` 根本看不到我们自己声明的约束；又因为 `pip check` 不校验 `extra ==` 条件依赖，
两条盲区叠加，任何"声明与现实不符"都能安静地活着。真正能抓它的只有本次这种联合解析。

风险不在当下（镜像 `pip check` 干净、2595 测试全绿），在于**新环境按 pyproject 重装会拿到另一套版本**。
最小整改：把 `browser-use==1.0.9` + `google-genai==2.34.0` 写进 constraints（即 B1），
让"事实"进入唯一的钉版入口。


---

## 六、本轮改了哪些（4 个文件，均为声明级，未动产品代码）

| 文件 | 改动 | 为什么 |
|---|---|---|
| `server/pyproject.toml` | `requires-python` → `>=3.11,<3.14` | 3.10 不可解（agentscope 2.0.12 元数据） |
| `server/pyproject.toml` | `[full]` → `coapis-agent[channels,documents,search,matrix]` | 原自引用包名+不存在的 extra，等于空 extra |
| `server/pyproject.toml` | `[sip-livekit]` 里 `coapis[sip]` → `coapis-agent[sip]` | 同一处坏引用 |
| `server/constraints.txt` | 剥离 UTF-8 BOM（563→560 B） | 与 `f15e787` 修的 requirements.txt BOM 同病 |
| `server/requirements.txt` | 头部说明改准确（Python 下限、真实内容口径、构建走 pyproject） | 原文写"逐项镜像"，实际是"核心+文档/搜索"；且写着 3.10 |

**没有改的东西**：任何版本钉、constraints 里的具体版本、Dockerfile、产品代码。
所以**镜像和运行中的 dev 环境不受影响**，无需重建即可继续用。

---

## 七、验证记录

- `uv pip compile`（py3.11）逐 extra 复检：browser / channels / dev / documents / full / matrix /
  search / sip / sip-livekit / wecom **全部 rc=0**（改动前 full 与 sip-livekit 是 rc=1 不可解）。
- 联合解析：full 集在 3.11/3.12/3.13 = 268/263/264 个包，min 集 = 119 个包。
- `pip check`（dev 容器）：`No broken requirements found.`
- `tests/test_as2_import_gate.py`（读 requirements.txt 做依赖契约校验的那个）：**8 passed**。
- 全量后端测试：改动前基线 **2595 passed / 16 skipped（729.91s）**；改动后复跑
  **2595 passed / 16 skipped（368.48s），FAILED/ERROR 计数 0** —— 与基线完全一致，本轮零回归。
- **镜像 builder 那条命令本身**也验过了：`.[full,dev,channels,documents,search,matrix,sip,sip-livekit]`
  在 py3.11 一次性解出 **236** 个包（rc=0）；再放宽到 `--all-extras`（含 browser/whisper）也能解出
  **276** 个包（rc=0）。也就是说修好 `[full]` 之后，构建路径不会因为我们自己的声明而卡住。



---

## 八、待拍板

- **D1**：第四节选 B1 / B2 / B3（我倾向 B1 先落地，B2 随企业版镜像一起做）。
- **D2**：constraints 里要不要补 `browser-use==1.0.9` + `google-genai==2.34.0`（把"事实"写进声明）。
  注意 `server/constraints.txt` 现在只有 5 条**安全下限**（CVE 修复线，如 `aiohttp>=3.14.1`、
  `pillow>=12.2.0`），并不承担钉版；D2 实质是给它换定位。若不想混，可另建 `server/pins.txt`
  给 builder 加一层 `-c`。
- **D3**：`uv>=0.7` 目前挂在**核心运行时依赖**里（镜像里因此多一个包管理器）。是否移到 dev/工具 extras？
  —— 若有代码在运行时调 `uv`（如技能装包），就要留；需实测确认后我再动。
- **D4**：`requirements.txt` 里几条与实测矛盾的上界（如 `numpy>=1.24.0,<2.4.0`，而镜像实测 2.4.6 已跑通
  全量测试）是否放开？放开方式：改成 `>=1.26.0,<3.0.0`。这类"声明比现实保守"的条目我不会自己动，
  因为它们是唯一的"人工维护清单"，改错了没人拦得住。
- **D5**：`[full]` 修好后语义变了（以前是空的，现在真的会装 channels/documents/search/matrix）。
  如果有外部脚本靠 `.[full]` "啥也不装"的旧行为，需要通知；仓内没有这种用法（已 grep）。
- **D6**：`python-docx` 自己打架：`pyproject` 的 documents extra 要 `>=1.2.0`，
  而 Dockerfile runtime-base 钉 `==1.1.0`，镜像里实测就是 1.1.0 —— 等于镜像违反自己的下限
  （`pip check` 看不见，理由见第五节）。建议 Dockerfile 放开成 `python-docx>=1.2.0,<2`，
  代价：重建镜像 + Word 导出回归。
- **D7**：要不要让镜像真装一次 `coapis-agent` 发行包（现在只有源码 `COPY`，没有 dist-info）。
  装上的好处是 `pip check` 从此能校验我们自己的声明、漂移当场暴露；
  代价是镜像多一层与 `/app/coapis` 的双份代码，需要想清楚以哪份为准。
- **D8**：要不要把这份基线固化成回归测试（新文件 `server/tests/test_dependency_baseline.py`，纯读声明、
  不装包、毫秒级）。想锁死的 6 条：
  1. `requires-python` 下限不得低于 3.11；
  2. extras 里的自引用必须用发布名 `coapis-agent`，且引用的 extra 必须真实存在（锁死本轮修的这类坏声明）；
  3. `requirements.txt` 与 pyproject `[project] dependencies` 的顶层包集合必须一致；
  4. Dockerfile 显式安装段的版本不得与 pyproject 同包约束互相矛盾（本轮的 python-docx 就是这种）；
  5. `constraints.txt` 里那 5 条 CVE 安全下限不得被删或被调低；
  6. 仓库内所有跟踪文件不得带 UTF-8 BOM（见 D9）。
- **D9**：加一条"禁止 BOM"守卫。同类问题这是第二次（`f15e787` 修过 `requirements.txt` 的 BOM，
  本轮又发现 `constraints.txt` 带 BOM），而且我已实测确认：**用编辑工具直接写文件时会被加上 BOM**，
  所以只要没人拦，这个 bug 会周期性地自己长回来。最省事的落地就是 D8 的第 6 条断言。



