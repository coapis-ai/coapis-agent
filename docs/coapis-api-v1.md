# CoApis API v1 — External Integration Manual

> Complete API reference and integration guide for external system developers.
> Applicable version: current code on the main branch (this API has not shipped in any tag yet; v1.3.13 and earlier tags do not include it).
> Every example below was verified live against the dev environment (first verified 2026-12-18; re-verified 2026-12-27: all endpoints in service, 401 contracts and error strings reconciled one by one).

---

## Table of contents

1. [Overview](#1-overview)
2. [Quick start](#2-quick-start)
3. [Authentication and keys](#3-authentication-and-keys)
4. [Key management API (admin side)](#4-key-management-api-admin-side)
5. [External endpoints in detail](#5-external-endpoints-in-detail)
6. [Full error-code table](#6-full-error-code-table)
7. [Rate limits, quotas, and security gates](#7-rate-limits-quotas-and-security-gates)
8. [Limits and specifications](#8-limits-and-specifications)
9. [Integration examples](#9-integration-examples)
10. [Integration checklist and FAQ](#10-integration-checklist-and-faq)

---

## 1. Overview

CoApis API v1 is an **OpenAI-compatible** external HTTP API that lets external
systems call CoApis scene-agent capabilities with an API key:

- **Chat completion**: `POST /api/coapisapi/v1/chat/completions` (streaming SSE / aggregated non-streaming)
- **Interrupt a task**: `POST /api/coapisapi/v1/chat/stop`
- **Usage query**: `GET /api/coapisapi/v1/usage`
- **File upload / listing**: `POST /api/coapisapi/v1/files`, `GET /api/coapisapi/v1/files/list`
- **Key and scene info**: `GET /api/coapisapi/v1/scene`

Design points (read before integrating):

| Property | Description |
|---|---|
| Auth | Request header `X-API-Key: cak-…` (**not** `Authorization: Bearer`) |
| Scene lock | Each key binds one scene; callers **cannot** switch scene or agent |
| Model field | The `model` field is ignored; the actual model comes from the scene config |
| Identity modes | Mode A (key owner account) / Mode B (`map_users` end-user mapping) |
| Session resume | Responses return `session_id` / `chat_id`; on resume the server injects history automatically |
| Error shape | Uniform OpenAI-style `{"error": {"code", "message", "type"}}` |
| Reasoning content | Streams expose only final answer text; reasoning / tool events **never leave the server** |

---

## 2. Quick start

### 2.1 Create a key

Admin signs in to CoApis → open **Admin console (`/admin`) → "API Keys" tab → Create**,
and fill in: key name, bound scene, owner user (required in mode A).
The plaintext key is shown **exactly once** after creation (shaped like `cak-xxxxxxxx…`, 47 characters total);
save it immediately and safely. The system stores only a SHA-256 hash — **if lost, the only remedy is rotation**.

You can also create keys via the admin API (see [§4](#4-key-management-api-admin-side)).

### 2.2 First call

```bash
curl -s -X POST "https://your-coapis.example.com/api/coapisapi/v1/chat/completions" \
  -H "X-API-Key: cak-your-key" \
  -H "Content-Type: application/json" \
  -d '{
    "messages": [{"role": "user", "content": "你好，介绍一下你自己"}],
    "stream": false
  }'
```

Successful response (non-streaming):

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

> `session_id` / `chat_id` are used to resume sessions; see [§5.2.4](#524-session-semantics-resume-and-history).

---

## 3. Authentication and keys

### 3.1 Auth method

All external endpoints (`/api/coapisapi/v1/*`) require the request header:

```
X-API-Key: cak-<43-char random string>
```

- Missing → `401 invalid_api_key` (message: `Missing API key`)
- Wrong → `401 invalid_api_key` (`Invalid API key`)
- Disabled → `401 invalid_api_key` (`API key disabled`)
- Expired → `401 invalid_api_key` (`API key expired`)

### 3.2 Two identity modes

| | Mode A (default) | Mode B (`map_users=true`) |
|---|---|---|
| Key attribute | `owner_user` required | `owner_user` optional |
| Request `user` field | **must not be sent** (sending → 400) | **required** (missing → 400) |
| Execution identity | Key owner account | End-user identifier maps to an isolated CoApis account (`coapisapi_<identifier>`), auto-created on first use |
| Default session | `openapi:<key_id>` | `openapi:<key_id>:<username>` |
| Usage / quota scope | Owner account, accumulated per month | Each end user accumulated separately |

Mode B suits SaaS scenarios where "one key serves many end users": file
spaces, sessions, and usage of different end users stay isolated from each other.

### 3.3 Key security properties

- The plaintext is returned once at creation / rotation only; list and detail views return `key_prefix + "…"` only.
- Stored as a SHA-256 hash plus the first-8-character prefix; the server cannot reverse it to plaintext.
- Supported: enable/disable, expiry (`expires_at`, Unix seconds), IP whitelist, Origin whitelist,
  per-minute rate limit, monthly token quota.

---

## 4. Key management API (admin side)

The admin side uses CoApis login state (`Authorization: Bearer <jwt>`) plus the `admin:admin` permission;
it is fully separate from the external `X-API-Key` scheme. Errors use the framework default `{"detail": …}` shape.

UI entry: **Admin console (`/admin`) → "API Keys"**.

### 4.1 List

```
GET /api/admin/open-keys?scene_id=<optional>&include_disabled=<bool, default false>
```

Returns: `{"keys": [ …key objects… ], "total": N}`.
Key object fields: `id, name, scene_id, owner_user, key_prefix, map_users,
provider_id, rate_limit_per_min, token_quota_monthly, ip_whitelist,
origin_whitelist, enabled, expires_at, created_by, created_at, last_used_at`.

### 4.2 Create

```
POST /api/admin/open-keys
{
  "name": "Order-system integration",
  "scene_id": "agricultural-quality-certification",
  "owner_user": "admin",          // required when map_users=false
  "map_users": false,
  "rate_limit_per_min": 60,       // optional
  "token_quota_monthly": 1000000, // optional
  "ip_whitelist": "10.0.0.0/8, 1.2.3.4",   // optional, empty = unrestricted
  "origin_whitelist": "https://oa.example.com", // optional, empty = unrestricted
  "expires_at": 1798205573        // optional, Unix seconds
}
```

Returns: `{"api_key": "cak-…", "key_prefix": "cak-xxxx", "warning": "Show once; cannot be retrieved later"}`.

Error: `400 {"detail": "owner_user is required when map_users is false (mode A)"}`
(mode A without an owner — otherwise that key would 500 on every chat, so creation blocks it).

### 4.3 Partial update / rotate / delete

```
PATCH  /api/admin/open-keys/{id}     # any subset of name/map_users/limits/whitelists/enabled/expires_at
POST   /api/admin/open-keys/{id}/rotate   # generate a new plaintext; the old one dies immediately
DELETE /api/admin/open-keys/{id}
```

Rotation returns the same shape as creation (`api_key` plaintext visible this once only). Not found → `404 {"detail": "Key not found"}`.

---

## 5. External endpoints in detail

Base path: `{host}/api/coapisapi/v1`. All keys in the examples below are placeholders.

### 5.1 GET `/scene` — key and scene info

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

- `status`: `active` / `disabled` (scene disabled) / `missing` (bound scene deleted).
- Purpose: pre-integration self-check of key validity, bound scene, and scene availability.

### 5.2 POST `/chat/completions` — chat completion (core)

#### 5.2.1 Request body

| Field | Type | Required | Description |
|---|---|---|---|
| `messages` | array | ✅ | Conversation array; see rules below |
| `stream` | bool | no, default `true` | `true`=SSE streaming; `false`=aggregated JSON |
| `user` | string | required in mode B | End-user identifier |
| `session_id` | string | no | Resume a session; default creates a new session per key |
| `context` | array | no | External context (the only external input channel), ≤32KB |
| `files` | array | no | File references (`file_ref` returned by `/files`) |
| `model` | string | no | **ignored**; the model is locked by the scene |

`messages` rules:

- Roles support `system` / `user` / `assistant` only; other roles → 400.
- **The last message must be `role=user` with non-empty content**, otherwise 400.
- `content` accepts a string, or a `[{"type":"text","text":"…"}]` array (the text parts are used).
- Multiple `system` messages are merged and injected as a prefix (the console chain has no separate system semantics).
- When `context` is non-empty it is prepended before the last user message as a
  `[外部上下文 External Context]` separator block — the model-visible external knowledge channel.

#### 5.2.2 Non-streaming response (`stream=false`)

Shape as in [§2.2](#22-first-call). Extra fields: `session_id`, `chat_id`.

#### 5.2.3 Streaming response (`stream=true`, default)

Response headers carry `X-CoApis-Session-Id` and `X-CoApis-Chat-Id` (for resume; **read them before consuming the stream**).

SSE events are OpenAI chunk-shaped and carry answer-text deltas only:

```
data: {"id": "chatcmpl-3ff105ea…", "object": "chat.completion.chunk", "created": 1797601036, "model": "coapis-scene", "choices": [{"index": 0, "delta": {"content": "收到"}, "finish_reason": null}]}

data: {"id": "chatcmpl-3ff105ea…", "object": "chat.completion.chunk", "created": 1797601037, "model": "coapis-scene", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}

data: [DONE]
```

Concatenation rule: append `choices[0].delta.content` in arrival order; `finish_reason="stop"`
and `[DONE]` mark the end. Reasoning, tool calls, approval events and other internals **never** appear in the stream.

#### 5.2.4 Session semantics (resume and history)

- Every successful call creates (or reuses) a session; the response returns `session_id`.
- **Resume**: send `"session_id": "<previous value>"` in the next request and **send only the new message** —
  the server automatically injects the session's most recent ≤20 rounds of user/assistant text history.
- Session ownership check: resuming a session of **another user / another key / the console** always returns `404 not_found`
  (existence is not leaked).
- Re-sending full history yourself on resume also works, but history would be duplicated; not recommended.
- Interrupt an in-flight task: see [§5.3](#53-post-chatstop--interrupt-a-task).

### 5.3 POST `/chat/stop` — interrupt a task

```
POST /api/coapisapi/v1/chat/stop
{"chat_id": "", "user": ""}     // both optional; the body may be omitted entirely
```

| Input | Semantics |
|---|---|
| `chat_id` empty | Stop **all** active tasks under the current identity (executor) |
| `chat_id` non-empty | Stop only that session; the session must belong to this key, otherwise 404 |
| `user` | In mode B, specifies the end user |

Returns: `{"ok": true, "message": "Chat stopped" | "Stopped N active task(s)" | "No active task found"}`.

### 5.4 GET `/usage` — current-month usage

```
GET /api/coapisapi/v1/usage?user=<required in mode B>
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

Scope: accumulated in the current month (UTC calendar month); `quota_monthly` is the quota configured on the key (null = unlimited).

### 5.5 POST `/files` — upload a file

`multipart/form-data`:

| Field | Required | Description |
|---|---|---|
| `file` | ✅ | The file body, ≤64MB |
| `path` | no, default `/` | Target directory (inside the executor's own file space) |
| `category` | no, default `files` | Category |
| `user` | no | Mode B end user |

```bash
curl -X POST https://host/api/coapisapi/v1/files \
  -H "X-API-Key: cak-…" \
  -F "file=@report.pdf" -F "path=/2026-12"
```

```json
{"file_ref": "media/e2e_red.png", "name": "e2e_red.png", "size": 178}
```

- `file_ref` is used to reference the file in chat: `"files": ["media/e2e_red.png"]` in `/chat/completions`.
- **Same path + same name overwrites** (`overwrite=True`); a different name creates a new file.
- Files land in the executor's (owner / mapped user) own file space; callers cannot read or write others' files.
- Over limit → 400 `invalid_request` (`File exceeds 64MB limit`).

### 5.6 GET `/files/list` — list files

```
GET /api/coapisapi/v1/files/list?path=/&category=files&user=<mode B>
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

## 6. Full error-code table

External endpoints share one error shape:

```json
{"error": {"code": "<code>", "message": "<message>", "type": "<code>"}}
```

| HTTP | code | message (verbatim from live responses) | Trigger |
|---|---|---|---|
| 400 | `invalid_request` | `map_users API key requires the 'user' field` | Mode B key without `user` |
| 400 | `invalid_request` | `This API key does not enable map_users; remove the 'user' field` | Mode A key sent `user` |
| 400 | `invalid_request` | `'messages' must not be empty` | Empty `messages` |
| 400 | `invalid_request` | `Unsupported role: '<role>'` | Invalid role (not system/user/assistant) |
| 400 | `invalid_request` | `The last message must be role='user' with non-empty content` | Last message not user or empty |
| 400 | `invalid_request` | `'context' must be JSON-serializable` | `context` contains a non-serializable object |
| 400 | `invalid_request` | `'context' exceeds 32768 bytes` | Context over 32KB |
| 400 | `invalid_request` | `File exceeds 64MB limit` | Upload over limit |
| 400 | `invalid_request` | `Upload failed: <reason>` | Storage write failure |
| 401 | `invalid_api_key` | `Missing API key` | No `X-API-Key` header |
| 401 | `invalid_api_key` | `Invalid API key` | Key unknown / deleted |
| 401 | `invalid_api_key` | `API key disabled` | Key disabled |
| 401 | `invalid_api_key` | `API key expired` | Past `expires_at` |
| 402 | `quota_exceeded` | `Monthly token quota <N> exceeded` | Monthly usage over quota |
| 403 | `ip_not_whitelisted` | `Client IP is not in the key whitelist` | IP not whitelisted (first XFF hop or connection IP) |
| 403 | `origin_not_whitelisted` | `Origin is not in the key whitelist` | Origin/Referer not whitelisted |
| 403 | `scene_disabled` | `Scene is disabled: <scene_id>` | Bound scene disabled |
| 404 | `not_found` | `Session not found for this API key` | Resume / stop session not owned by this key |
| 404 | `not_found` | `Scene not found for this API key: <id>` | Bound scene deleted |
| 429 | `rate_limit_exceeded` | `Too many requests` | Over per-minute limit (with `Retry-After` header, in seconds) |
| 500 | `server_error` | `API key has no owner_user configured` | Mode A without owner (blocked at creation; legacy keys may still hit it) |
| 500 | `server_error` | `Failed to provision user <u>` | Auto user provisioning failed |
| 500 | `server_error` | `Upstream chat did not stream` / `…returned no body` | Upstream chain failure |
| 503 | `server_error` | `Service temporarily unavailable` / `Chat manager not available` | Service not ready |

Admin-side endpoints (`/api/admin/open-keys*`) use the `{"detail": …}` shape:
`400 owner_user is required…`, `404 Key not found`; missing/expired login state goes through the
platform's unified auth error (e.g. `{"detail": "Missing authentication token"}`).

---

## 7. Rate limits, quotas, and security gates

| Mechanism | Scope | Behavior |
|---|---|---|
| Rate limit `rate_limit_per_min` | **Per key**, 60s sliding window, **covers all external endpoints** (including /scene, /files, /usage, /stop) | Over limit → 429 + `Retry-After: <seconds>` |
| Quota `token_quota_monthly` | Per **execution identity** (mode A = owner, mode B = each mapped user), UTC calendar month | Over quota → 402 |
| IP whitelist `ip_whitelist` | Comma/space separated; single IPs and CIDR; empty = unrestricted; first X-Forwarded-For hop used | Mismatch → 403 |
| Origin whitelist `origin_whitelist` | `scheme://host[:port]` or bare `host[:port]`; falls back to Referer when Origin is absent | Mismatch → 403 |
| Expiry `expires_at` | Unix seconds | Expired → 401 |

> Deployment note: rate limiting is counted **in-process per instance**. With multiple replicas each replica counts independently,
> so actual total throughput ≈ replicas × limit; add gateway-level global limiting when precise global control is needed.

---

## 8. Limits and specifications

| Item | Value |
|---|---|
| Key plaintext length | `cak-` + 43 characters |
| Single upload | ≤64MB |
| `context` cap | 32KB (UTF-8) |
| Resume history injection | Most recent 20 rounds of user/assistant plain text |
| Streaming delta granularity | Server-side token-level deltas; clients concatenate |
| `messages` roles | system / user / assistant (no tools / function semantics) |
| Scene | One key, one scene; not switchable |

---

## 9. Integration examples

### 9.1 curl (streaming)

```bash
curl -N -X POST "https://host/api/coapisapi/v1/chat/completions" \
  -H "X-API-Key: cak-…" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"写一封请假邮件"}],"stream":true}'
```

### 9.2 Python (requests, streaming + resume)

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
text2, _ = chat([{"role": "user", "content": "暗号是什么？"}], session_id=sess)  # history injected automatically
```

### 9.3 Python (official OpenAI SDK)

The wire format is OpenAI-compatible, but auth uses the `X-API-Key` header, injected via `default_headers`:

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://host/api/coapisapi/v1",
    api_key="not-used",                      # placeholder is fine
    default_headers={"X-API-Key": "cak-…"},
)
resp = client.chat.completions.create(
    model="coapis-scene",                    # actually ignored
    messages=[{"role": "user", "content": "你好"}],
    stream=False,
)
print(resp.choices[0].message.content)
```

> Note: the SDK does not surface the `session_id` extension field (the response body carries extra keys the SDK parser may ignore);
> for resume, prefer the raw-HTTP style of 9.2, or read the SSE response header `X-CoApis-Session-Id`.

### 9.4 Node.js (fetch, streaming)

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

## 10. Integration checklist and FAQ

### Checklist

- [ ] Key created by an admin in the "API Keys" tab; mode A has an owner / mode B has `map_users` enabled
- [ ] Request header uses `X-API-Key` (not Bearer)
- [ ] Mode B sends `user` on every request
- [ ] Last `messages` entry is `user` and non-empty
- [ ] Streaming clients read `X-CoApis-Session-Id` before consuming the stream
- [ ] Resume sends only new messages (history is injected server-side)
- [ ] Handle the 429 (read `Retry-After`) and 402 (quota) branches
- [ ] Uploads ≤64MB; `context` ≤32KB
- [ ] Gateway-level global limiting added when deploying multiple replicas

### FAQ

**Q: How do I tell 401 from 403 when troubleshooting?**
401 = problem with the key itself (missing/wrong/disabled/expired); 403 = key is valid but blocked by a
security gate (IP/Origin whitelist, disabled scene). Check `error.code` to locate it.

**Q: Why does my `model` field have no effect?**
By design: the model is decided by the scene bound to the key; callers cannot switch it. `model` exists
only as an OpenAI-compatibility placeholder.

**Q: The session "forgets" after resuming?**
Check: ① `session_id` is the value returned by the previous response; ② the session belongs to the same key
(cross-key / console sessions always 404); ③ history injection carries plain-text rounds only (tool results
and system prompts are not injected).

**Q: How do I let the model see a file after uploading?**
Put the `file_ref` returned by `/files` into the `files` array of the chat request:
`{"messages":[…],"files":["media/a.png"]}`.

**Q: What happens if two directories upload files with the same name under one key?**
Same `path` + same name **overwrites**; different directories do not affect each other.

**Q: How are usage and quota computed?**
Per execution identity, accumulated per UTC calendar month (input+output). In mode B each
end user is counted separately.

**Q: Why is there no thinking process / tool calls in the stream?**
Externally only the final answer text is exposed; reasoning, tool, and approval events never leave the server.

**Q: Do keys survive a service restart?**
Yes. Keys live in the platform database and are unaffected by restarts; in-flight tasks are interrupted, though.

---

*Document version: 2026-12-27. If this document disagrees with the implementation, the source of truth is the code: external endpoints in `server/coapis/app/coapis_api/`, key management in `server/coapis/app/routers/admin/admin_open_keys.py`.*