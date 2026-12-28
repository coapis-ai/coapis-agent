# CoApis API v1 — 外部对接手册

> 面向外部系统开发者的完整 API 文档与对接说明。
> 适用版本：main 分支当前代码（本 API 尚未随任何 tag 发布，v1.3.13 及更早的 tag 版本均不包含）。
> 本文所有示例均在 dev 环境实测通过（2026-12-18 首测；2026-12-27 复测：全部端点在籍、401 契约与错误文案逐条对账一致）。

---

## 目录

1. [概述](#1-概述)
2. [快速开始](#2-快速开始)
3. [认证与密钥](#3-认证与密钥)
4. [密钥管理 API（管理端）](#4-密钥管理-api管理端)
5. [对外端点详解](#5-对外端点详解)
6. [错误码全表](#6-错误码全表)
7. [限流、配额与安全闸门](#7-限流配额与安全闸门)
8. [限制与规格](#8-限制与规格)
9. [对接示例](#9-对接示例)
10. [对接检查清单与 FAQ](#10-对接检查清单与-faq)

---

## 1. 概述

CoApis API v1 是一套 **OpenAI 兼容形态** 的对外 HTTP API，允许外部系统以
API Key 方式调用 CoApis 的场景智能体能力：

- **聊天补全**：`POST /api/coapisapi/v1/chat/completions`（流式 SSE / 非流式聚合）
- **中断任务**：`POST /api/coapisapi/v1/chat/stop`
- **用量查询**：`GET /api/coapisapi/v1/usage`
- **文件上传 / 列表**：`POST /api/coapisapi/v1/files`、`GET /api/coapisapi/v1/files/list`
- **密钥与场景信息**：`GET /api/coapisapi/v1/scene`

设计要点（对接前必读）：

| 特性 | 说明 |
|---|---|
| 认证 | 请求头 `X-API-Key: cak-…`（**不是** `Authorization: Bearer`） |
| 场景锁定 | 每个密钥绑定一个场景（scene），请求方**无法**切换场景或智能体 |
| 模型字段 | `model` 字段可忽略，实际模型由场景配置决定 |
| 身份模式 | 模式 A（密钥属主账号）/ 模式 B（`map_users` 终端用户映射） |
| 会话续接 | 响应回传 `session_id` / `chat_id`；续接时服务端自动注入历史轮次 |
| 错误形态 | 统一 OpenAI 风格 `{"error": {"code", "message", "type"}}` |
| 推理内容 | 流式只透出最终回答文本，reasoning / 工具事件**不出网** |

---

## 2. 快速开始

### 2.1 创建密钥

管理员登录 CoApis → 打开 **管理后台（`/admin`）→ 「API 密钥」tab → 新建**，
填写：密钥名称、绑定场景、属主用户（模式 A 必填）。
创建成功后明文密钥**仅展示一次**（形如 `cak-xxxxxxxx…`，共 47 字符），
请立即妥善保存；系统只存 SHA-256 哈希，**遗失只能轮换**。

也可用管理端 API 创建（见 [§4](#4-密钥管理-api管理端)）。

### 2.2 第一次调用

```bash
curl -s -X POST "https://your-coapis.example.com/api/coapisapi/v1/chat/completions" \
  -H "X-API-Key: cak-你的密钥" \
  -H "Content-Type: application/json" \
  -d '{
    "messages": [{"role": "user", "content": "你好，介绍一下你自己"}],
    "stream": false
  }'
```

成功响应（非流式）：

```json
{
  "id": "chatcmpl-389cfd591fb4496cb61c408886a9fea4",
  "object": "chat.completion",
  "created": 1797601025,
  "model": "coapis-scene",
  "choices": [
    {
      "index": 0,
      "message": {"role": "assistant", "content": "你好，我是…"},
      "finish_reason": "stop"
    }
  ],
  "usage": {
    "prompt_tokens": 12544,
    "completion_tokens": 17,
    "total_tokens": 12561,
    "cached_tokens": 0
  },
  "session_id": "openapi:c46d0062ba9444ce8a47ae3fc4979693",
  "chat_id": "389cfd591fb4496cb61c408886a9fea4"
}
```

> `session_id` / `chat_id` 用于续接会话，见 [§5.2.4](#524-会话语义续接与历史)。

---

## 3. 认证与密钥

### 3.1 认证方式

所有对外端点（`/api/coapisapi/v1/*`）都要求请求头：

```
X-API-Key: cak-<43 位随机串>
```

- 缺失 → `401 invalid_api_key`（message: `Missing API key`）
- 错误 → `401 invalid_api_key`（`Invalid API key`）
- 已停用 → `401 invalid_api_key`（`API key disabled`）
- 已过期 → `401 invalid_api_key`（`API key expired`）

### 3.2 两种身份模式

| | 模式 A（默认） | 模式 B（`map_users=true`） |
|---|---|---|
| 密钥属性 | `owner_user` 必填 | `owner_user` 可空 |
| 请求 `user` 字段 | **禁止传**（传了 → 400） | **必填**（不传 → 400） |
| 执行身份 | 密钥属主账号 | 终端用户标识映射到独立 CoApis 账号（`coapisapi_<标识>`），首次自动建号 |
| 会话默认值 | `openapi:<key_id>` | `openapi:<key_id>:<username>` |
| 用量/配额口径 | 属主账号当月累计 | 各终端用户分别累计 |

模式 B 适合"一个密钥服务多个终端用户"的 SaaS 场景：不同终端用户的文件空间、
会话、用量彼此隔离。

### 3.3 密钥安全属性

- 明文仅创建 / 轮换时返回一次；列表与详情只回 `key_prefix + "…"`。
- 落库为 SHA-256 哈希 + 前 8 位前缀，服务端不可逆推出明文。
- 支持：启用/停用、有效期（`expires_at`，Unix 秒）、IP 白名单、Origin 白名单、
  每分钟限流、月度 token 配额。

---

## 4. 密钥管理 API（管理端）

管理端走 CoApis 登录态（`Authorization: Bearer <jwt>`）+ `admin:admin` 权限，
与对外 `X-API-Key` 体系互不干扰。错误形态为框架默认 `{"detail": …}`。

UI 入口：**管理后台（`/admin`）→ 「API 密钥」**。

### 4.1 列表

```
GET /api/admin/open-keys?scene_id=<可选>&include_disabled=<bool，默认 false>
```

返回：`{"keys": [ …密钥对象… ], "total": N}`。
密钥对象字段：`id, name, scene_id, owner_user, key_prefix, map_users,
provider_id, rate_limit_per_min, token_quota_monthly, ip_whitelist,
origin_whitelist, enabled, expires_at, created_by, created_at, last_used_at`。

### 4.2 创建

```
POST /api/admin/open-keys
{
  "name": "订单系统对接",
  "scene_id": "agricultural-quality-certification",
  "owner_user": "admin",          // map_users=false 时必填
  "map_users": false,
  "rate_limit_per_min": 60,       // 可选
  "token_quota_monthly": 1000000, // 可选
  "ip_whitelist": "10.0.0.0/8, 1.2.3.4",   // 可选，空=不限
  "origin_whitelist": "https://oa.example.com", // 可选，空=不限
  "expires_at": 1798205573        // 可选，Unix 秒
}
```

返回：`{"api_key": "cak-…", "key_prefix": "cak-xxxx", "warning": "Show once; cannot be retrieved later"}`。

错误：`400 {"detail": "owner_user is required when map_users is false (mode A)"}`
（模式 A 未填属主——否则该密钥聊天时恒 500，故创建即拦截）。

### 4.3 部分更新 / 轮换 / 删除

```
PATCH  /api/admin/open-keys/{id}     # name/map_users/限额/白名单/enabled/expires_at 任意子集
POST   /api/admin/open-keys/{id}/rotate   # 生成新明文，旧明文即刻失效
DELETE /api/admin/open-keys/{id}
```

轮换返回同创建形态（`api_key` 明文仅此次可见）。不存在 → `404 {"detail": "Key not found"}`。

---

## 5. 对外端点详解

基础路径：`{host}/api/coapisapi/v1`。以下示例密钥均为占位。

### 5.1 GET `/scene` — 密钥与场景信息

```
GET /api/coapisapi/v1/scene
X-API-Key: cak-…
```

```json
{
  "key_id": "3aaaaff8bfd14934b8b9ef7f18ed7975",
  "key_name": "e2e-verify-A",
  "scene_id": "agricultural-quality-certification",
  "owner_user": "admin",
  "map_users": false,
  "status": "active",
  "scene": {
    "id": "agricultural-quality-certification",
    "name": "质量认证",
    "description": "农产品质量认证辅助…",
    "skills": [],
    "status": "active"
  }
}
```

- `status`：`active` / `disabled`（场景被停用）/ `missing`（绑定的场景已删除）。
- 用途：对接前自检密钥有效性、确认绑定场景、确认场景是否可用。

### 5.2 POST `/chat/completions` — 聊天补全（核心）

#### 5.2.1 请求体

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `messages` | array | ✅ | 对话数组，见下方规则 |
| `stream` | bool | 否，默认 `true` | `true`=SSE 流式；`false`=聚合 JSON |
| `user` | string | 模式 B 必填 | 终端用户标识 |
| `session_id` | string | 否 | 续接会话；缺省按 key 新建会话 |
| `context` | array | 否 | 外部上下文（唯一外部输入通道），≤32KB |
| `files` | array | 否 | 文件引用列表（`/files` 返回的 `file_ref`） |
| `model` | string | 否 | **忽略**，模型由场景锁定 |

`messages` 规则：

- 角色仅支持 `system` / `user` / `assistant`，其他角色 → 400。
- **最后一条必须是 `role=user` 且内容非空**，否则 400。
- `content` 支持字符串，或 `[{"type":"text","text":"…"}]` 数组（取 text 部分）。
- 多条 `system` 消息会合并为前缀注入（console 链路无独立 system 语义）。
- `context` 非空时以 `[外部上下文 External Context]` 分隔块前插在最后一条
  user 消息前，作为模型可见的外部知识通道。

#### 5.2.2 非流式响应（`stream=false`）

形态见 [§2.2](#22-第一次调用)。额外字段：`session_id`、`chat_id`。

#### 5.2.3 流式响应（`stream=true`，默认）

响应头含 `X-CoApis-Session-Id` 与 `X-CoApis-Chat-Id`（续接用，**请先读取再消费流**）。

SSE 事件为 OpenAI chunk 形态，仅含回答文本增量：

```
data: {"id": "chatcmpl-3ff105ea…", "object": "chat.completion.chunk", "created": 1797601036, "model": "coapis-scene", "choices": [{"index": 0, "delta": {"content": "收到"}, "finish_reason": null}]}

data: {"id": "chatcmpl-3ff105ea…", "object": "chat.completion.chunk", "created": 1797601037, "model": "coapis-scene", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}

data: [DONE]
```

拼接规则：按到达顺序追加 `choices[0].delta.content`；`finish_reason="stop"`
与 `[DONE]` 为结束标志。reasoning、工具调用、审批等内部事件**不会**出现在流中。

#### 5.2.4 会话语义（续接与历史）

- 每次成功调用都会产生（或复用）一个会话；响应回传 `session_id`。
- **续接**：下次请求带 `"session_id": "<上次返回值>"`，**只需发送新消息**——
  服务端会自动把该会话最近 ≤20 轮 user/assistant 文本历史注入上下文。
- 会话归属校验：续接**别人 / 别的密钥 / 控制台**的会话一律 `404 not_found`
  （不泄漏存在性）。
- 若你在续接时仍自行重发全量历史，也可工作，但历史会重复，不建议。
- 中断进行中任务：见 [§5.3](#53-post-chatstop--中断任务)。

### 5.3 POST `/chat/stop` — 中断任务

```
POST /api/coapisapi/v1/chat/stop
{"chat_id": "", "user": ""}     // 均可缺省；body 可整体省略
```

| 入参 | 语义 |
|---|---|
| `chat_id` 空 | 停止该执行者（当前身份）名下**全部**活跃任务 |
| `chat_id` 非空 | 只停该会话；会话须属本密钥，否则 404 |
| `user` | 模式 B 时指定终端用户 |

返回：`{"ok": true, "message": "Chat stopped" | "Stopped N active task(s)" | "No active task found"}`。

### 5.4 GET `/usage` — 当月用量

```
GET /api/coapisapi/v1/usage?user=<模式 B 必填>
```

```json
{
  "username": "admin",
  "period": "month",
  "input_tokens": 9416400,
  "output_tokens": 745624,
  "total_tokens": 10162024,
  "cached_tokens": 239757,
  "quota_monthly": null
}
```

口径：当月（UTC 自然月）累计；`quota_monthly` 为密钥配置的配额（null=不限）。

### 5.5 POST `/files` — 上传文件

`multipart/form-data`：

| 字段 | 必填 | 说明 |
|---|---|---|
| `file` | ✅ | 文件本体，≤64MB |
| `path` | 否，默认 `/` | 目标目录（执行者自己的文件空间） |
| `category` | 否，默认 `files` | 分类 |
| `user` | 否 | 模式 B 终端用户 |

```bash
curl -X POST https://host/api/coapisapi/v1/files \
  -H "X-API-Key: cak-…" \
  -F "file=@report.pdf" -F "path=/2026-12"
```

```json
{"file_ref": "media/e2e_red.png", "name": "e2e_red.png", "size": 178}
```

- `file_ref` 用于聊天引用：`/chat/completions` 的 `files: ["media/e2e_red.png"]`。
- **同路径同名覆盖写**（`overwrite=True`），不同名才新建。
- 文件落在执行者（属主 / 映射用户）自己的文件空间，请求方无法读写他人文件。
- 超限 → 400 `invalid_request`（`File exceeds 64MB limit`）。

### 5.6 GET `/files/list` — 列出文件

```
GET /api/coapisapi/v1/files/list?path=/&category=files&user=<模式 B>
```

```json
{
  "path": "/",
  "category": "files",
  "items": [
    {"name": "2026-12", "path": "/2026-12", "is_dir": true, "size": 0},
    {"name": "e2e_red.png", "path": "/media/e2e_red.png", "is_dir": false, "size": 178}
  ]
}
```

---

## 6. 错误码全表

对外端点统一错误形态：

```json
{"error": {"code": "<code>", "message": "<message>", "type": "<code>"}}
```

| HTTP | code | message（实测原文） | 触发条件 |
|---|---|---|---|
| 400 | `invalid_request` | `map_users API key requires the 'user' field` | 模式 B 密钥未传 `user` |
| 400 | `invalid_request` | `This API key does not enable map_users; remove the 'user' field` | 模式 A 密钥传了 `user` |
| 400 | `invalid_request` | `'messages' must not be empty` | `messages` 为空 |
| 400 | `invalid_request` | `Unsupported role: '<role>'` | 非法角色（非 system/user/assistant） |
| 400 | `invalid_request` | `The last message must be role='user' with non-empty content` | 末条非 user 或空内容 |
| 400 | `invalid_request` | `'context' must be JSON-serializable` | `context` 含不可序列化对象 |
| 400 | `invalid_request` | `'context' exceeds 32768 bytes` | 上下文超 32KB |
| 400 | `invalid_request` | `File exceeds 64MB limit` | 上传超限 |
| 400 | `invalid_request` | `Upload failed: <原因>` | 存储写入失败 |
| 401 | `invalid_api_key` | `Missing API key` | 未带 `X-API-Key` |
| 401 | `invalid_api_key` | `Invalid API key` | 密钥不存在 / 已删除 |
| 401 | `invalid_api_key` | `API key disabled` | 密钥被停用 |
| 401 | `invalid_api_key` | `API key expired` | 超过 `expires_at` |
| 402 | `quota_exceeded` | `Monthly token quota <N> exceeded` | 当月用量超配额 |
| 403 | `ip_not_whitelisted` | `Client IP is not in the key whitelist` | IP 不在白名单（取 XFF 首段或连接 IP） |
| 403 | `origin_not_whitelisted` | `Origin is not in the key whitelist` | Origin/Referer 不在白名单 |
| 403 | `scene_disabled` | `Scene is disabled: <scene_id>` | 绑定场景被停用 |
| 404 | `not_found` | `Session not found for this API key` | 续接 / stop 的会话不属本密钥 |
| 404 | `not_found` | `Scene not found for this API key: <id>` | 绑定场景被删除 |
| 429 | `rate_limit_exceeded` | `Too many requests` | 超每分钟限流（带 `Retry-After` 头，单位秒） |
| 500 | `server_error` | `API key has no owner_user configured` | 模式 A 无属主（创建时已拦截，存量密钥可能触发） |
| 500 | `server_error` | `Failed to provision user <u>` | 自动建号失败 |
| 500 | `server_error` | `Upstream chat did not stream` / `…returned no body` | 上游链路异常 |
| 503 | `server_error` | `Service temporarily unavailable` / `Chat manager not available` | 服务未就绪 |

管理端端点（`/api/admin/open-keys*`）错误为 `{"detail": …}` 形态：
`400 owner_user is required…`、`404 Key not found`、登录态缺失/过期走平台
统一认证错误（如 `{"detail": "Missing authentication token"}`）。

---

## 7. 限流、配额与安全闸门

| 机制 | 口径 | 行为 |
|---|---|---|
| 限流 `rate_limit_per_min` | **每密钥**、60s 滑动窗口、**覆盖全部对外端点**（含 /scene、/files、/usage、/stop） | 超限 429 + `Retry-After: <秒>` |
| 配额 `token_quota_monthly` | 每**执行身份**（模式 A=属主，模式 B=各映射用户）、UTC 自然月 | 超限 402 |
| IP 白名单 `ip_whitelist` | 逗号/空格分隔；支持单 IP 与 CIDR；空=不限；取 X-Forwarded-For 首段 | 不匹配 403 |
| Origin 白名单 `origin_whitelist` | `scheme://host[:port]` 或裸 `host[:port]`；Origin 缺失回退 Referer | 不匹配 403 |
| 有效期 `expires_at` | Unix 秒 | 过期 401 |

> 部署提示：限流为**单实例进程内**计数。多副本部署时各副本独立计数，
> 实际总放行量 ≈ 副本数 × 限额；需要全局精确限流请在网关层叠加。

---

## 8. 限制与规格

| 项 | 值 |
|---|---|
| 密钥明文长度 | `cak-` + 43 字符 |
| 单次上传 | ≤64MB |
| `context` 上限 | 32KB（UTF-8） |
| 续接历史注入 | 最近 20 轮 user/assistant 纯文本 |
| 流式增量粒度 | 服务端 token 级增量，客户端自行拼接 |
| `messages` 角色 | system / user / assistant（无 tools / function 语义） |
| 场景 | 一密钥一场景，不可切换 |

---

## 9. 对接示例

### 9.1 curl（流式）

```bash
curl -N -X POST "https://host/api/coapisapi/v1/chat/completions" \
  -H "X-API-Key: cak-…" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"写一封请假邮件"}],"stream":true}'
```

### 9.2 Python（requests，流式 + 续接）

```python
import requests

BASE = "https://host/api/coapisapi/v1"
HEADERS = {"X-API-Key": "cak-…", "Content-Type": "application/json"}

def chat(messages, session_id=None, user=None):
    body = {"messages": messages, "stream": False}
    if session_id:
        body["session_id"] = session_id
    if user:
        body["user"] = user
    r = requests.post(f"{BASE}/chat/completions", headers=HEADERS, json=body, timeout=300)
    r.raise_for_status()
    d = r.json()
    return d["choices"][0]["message"]["content"], d["session_id"]

text, sess = chat([{"role": "user", "content": "记住暗号是香蕉"}])
text2, _ = chat([{"role": "user", "content": "暗号是什么？"}], session_id=sess)  # 历史自动注入
```

### 9.3 Python（OpenAI 官方 SDK）

接口形态 OpenAI 兼容，但认证头是 `X-API-Key`，需用 `default_headers` 注入：

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://host/api/coapisapi/v1",
    api_key="not-used",                      # 占位即可
    default_headers={"X-API-Key": "cak-…"},
)
resp = client.chat.completions.create(
    model="coapis-scene",                    # 实际被忽略
    messages=[{"role": "user", "content": "你好"}],
    stream=False,
)
print(resp.choices[0].message.content)
```

> 注意：SDK 不会回传 `session_id` 扩展字段（响应体含多余键，SDK 解析
> 可能忽略）；需要续接时建议直接用 9.2 的裸 HTTP 写法，或读取 SSE
> 响应头 `X-CoApis-Session-Id`。

### 9.4 Node.js（fetch，流式）

```js
const res = await fetch("https://host/api/coapisapi/v1/chat/completions", {
  method: "POST",
  headers: { "X-API-Key": "cak-…", "Content-Type": "application/json" },
  body: JSON.stringify({
    messages: [{ role: "user", content: "你好" }],
    stream: true,
  }),
});
const sessionId = res.headers.get("X-CoApis-Session-Id");
const reader = res.body.getReader();
const dec = new TextDecoder();
let buf = "";
while (true) {
  const { done, value } = await reader.read();
  if (done) break;
  buf += dec.decode(value, { stream: true });
  const lines = buf.split("\n\n"); buf = lines.pop();
  for (const l of lines) {
    if (!l.startsWith("data:")) continue;
    const body = l.slice(5).trim();
    if (body === "[DONE]") continue;
    const j = JSON.parse(body);
    const t = j.choices?.[0]?.delta?.content;
    if (t) process.stdout.write(t);
  }
}
```

---

## 10. 对接检查清单与 FAQ

### 检查清单

- [ ] 密钥由管理员在「API 密钥」tab 创建，模式 A 已填属主 / 模式 B 已开 `map_users`
- [ ] 请求头用 `X-API-Key`（不是 Bearer）
- [ ] 模式 B 每次请求带 `user`
- [ ] `messages` 末条为 `user` 且非空
- [ ] 流式客户端先读 `X-CoApis-Session-Id` 再消费流
- [ ] 续接只发新消息（历史由服务端注入）
- [ ] 处理 429（读 `Retry-After`）与 402（配额）分支
- [ ] 上传 ≤64MB；`context` ≤32KB
- [ ] 网关层（如部署多副本）叠加全局限流

### FAQ

**Q：401 和 403 怎么区分排查？**
401 = 密钥本身问题（缺失/错/停用/过期）；403 = 密钥有效但被安全闸门
（IP/Origin 白名单、场景停用）拦截。看 `error.code` 即可定位。

**Q：为什么我传了 `model` 没效果？**
设计如此：模型由密钥绑定的场景决定，请求方不可切换。`model` 仅为
OpenAI 兼容占位。

**Q：续接后会话"失忆"？**
确认：① `session_id` 是上次响应回传的值；② 会话属同一密钥
（跨密钥/控制台会话一律 404）；③ 历史注入只含纯文本轮次（工具结果
与系统提示不注入）。

**Q：上传后怎么让模型看文件？**
把 `/files` 返回的 `file_ref` 放进聊天请求的 `files` 数组：
`{"messages":[…],"files":["media/a.png"]}`。

**Q：同一个密钥两个目录上传同名文件会怎样？**
同 `path` 同名**覆盖**；不同目录互不影响。

**Q：用量和配额按什么口径算？**
按执行身份的 UTC 自然月 token 累计（input+output）。模式 B 下每个
终端用户单独算。

**Q：流式里为什么没有思考过程/工具调用？**
对外只透出最终回答文本；reasoning、工具、审批事件不出网。

**Q：服务重启后密钥还在吗？**
在。密钥存于平台数据库，重启不影响；但进行中的任务会被中断。

---

*文档版本：2026-12-27。如与实现不符，以源码实测为准：对外端点见 `server/coapis/app/coapis_api/`，密钥管理见 `server/coapis/app/routers/admin/admin_open_keys.py`。*