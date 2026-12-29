# CoApis API Reference

> CoApis RESTful API and SSE streaming interface documentation.
>
> **For external system integration, see the [CoApis API v1 External Integration Manual](../coapis-api-v1.md)**
> (`X-API-Key` authentication, OpenAI-compatible chat/files/usage, full error-code table, rate-limit and quota notes).
> This document covers the platform-internal / console path (JWT Bearer authentication).

---

## Basics

- **Base URL**: `http://<host>:4200/api/`
- **Authentication**: JWT token (Bearer)
- **Content-Type**: `application/json`

### Get Token
```
POST /api/auth/login
{
  "username": "admin",
  "password": "admin123"
}
```
Response:
```json
{
  "token": "eyJhbGciOiJIUzI1NiIs...",
  "username": "admin",
  "first_login": false,
  "default_agent_id": "user:admin"
}
```

---

## Auth API

| Method | Endpoint | Description |
|------|------|------|
| POST | `/api/auth/login` | Log in |
| POST | `/api/auth/register` | Register |
| POST | `/api/auth/refresh` | Refresh token |
| GET | `/api/auth/me` | Get current user info |

---

## Chat API

| Method | Endpoint | Description |
|------|------|------|
| POST | `/api/chat` | Send a message (SSE streaming response) |
| GET | `/api/chat/sessions` | Get session list |
| GET | `/api/chat/sessions/{id}` | Get session details |
| DELETE | `/api/chat/sessions/{id}` | Delete session |
| GET | `/api/chat/sessions/{id}/messages` | Get message history |

### Send Message
```
POST /api/chat
Content-Type: application/json
Authorization: Bearer <token>

{
  "session_id": "xxx",
  "message": "Help me analyze this data",
  "agent_id": "default",
  "files": ["file_id_1", "file_id_2"]
}
```
Response: SSE streaming output

---

## Agent API

| Method | Endpoint | Description |
|------|------|------|
| GET | `/api/agents` | Get agent list |
| POST | `/api/agents` | Create agent |
| GET | `/api/agents/{id}` | Get agent details |
| PUT | `/api/agents/{id}` | Update agent |
| DELETE | `/api/agents/{id}` | Delete agent |

---

## Files API

| Method | Endpoint | Description |
|------|------|------|
| POST | `/api/files/upload` | Upload file |
| GET | `/api/files` | Get file list |
| GET | `/api/files/{id}` | Download file |
| DELETE | `/api/files/{id}` | Delete file |
| PUT | `/api/files/{id}/rename` | Rename file |

---

## Skills API

| Method | Endpoint | Description |
|------|------|------|
| GET | `/api/skills` | Get skill list |
| POST | `/api/skills/install` | Install skill |
| DELETE | `/api/skills/{id}` | Uninstall skill |
| PUT | `/api/skills/{id}/enable` | Enable skill |
| PUT | `/api/skills/{id}/disable` | Disable skill |

---

## Channels API

| Method | Endpoint | Description |
|------|------|------|
| GET | `/api/channels` | Get channel list |
| POST | `/api/channels` | Create channel |
| PUT | `/api/channels/{id}` | Update channel |
| DELETE | `/api/channels/{id}` | Delete channel |
| POST | `/api/channels/{id}/test` | Test channel connection |

---

## Scheduled Tasks (Cron) API

| Method | Endpoint | Description |
|------|------|------|
| GET | `/api/cron` | Get task list |
| POST | `/api/cron` | Create task |
| PUT | `/api/cron/{id}` | Update task |
| DELETE | `/api/cron/{id}` | Delete task |
| POST | `/api/cron/{id}/run` | Run task manually |
| POST | `/api/cron/{id}/pause` | Pause task |
| POST | `/api/cron/{id}/resume` | Resume task |

---

## Admin API

| Method | Endpoint | Description |
|------|------|------|
| GET | `/api/admin/users` | Get user list |
| POST | `/api/admin/users` | Create user |
| PUT | `/api/admin/users/{id}` | Update user |
| DELETE | `/api/admin/users/{id}` | Delete user |
| POST | `/api/admin/users/reset-password` | Reset password |
| GET | `/api/admin/stats` | System statistics |
| GET | `/api/audit/logs` | Audit logs |

---

## Health Check

```
GET /api/health

Response:
{
  "status": "healthy",
  "timestamp": "2026-06-20T15:00:00",
  "version": "1.0.0"
}
```

---

## SSE Streaming Response

The chat endpoint streams responses via Server-Sent Events:

```
POST /api/chat

Response:
event: message
data: {"content": "你", "type": "token"}

event: message
data: {"content": "好", "type": "token"}

event: done
data: {"session_id": "xxx", "total_tokens": 150}
```

> Note: the sample keeps the streamed token chunks verbatim — `你` + `好` are the two characters of `你好` ("Hello"), demonstrating one chunk per token.

---

## Error Response

```json
{
  "detail": "Error description",
  "code": "ERROR_CODE"
}
```

Common error codes:
| Status Code | Description |
|--------|------|
| 400 | Invalid request parameters |
| 401 | Unauthenticated |
| 403 | Permission denied |
| 404 | Resource not found |
| 429 | Too many requests |
| 500 | Internal server error |
