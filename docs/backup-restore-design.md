# Backup & Restore Design

> **This document covers backup and restore at two levels**:
> - **System-administration level**: admin operations, backing up the whole system
> - **User level**: ordinary-user operations, backing up only their own data

---

# Part I: System-Administration Backup & Restore

## 1. Backup scope analysis

### 1.1 Current backup scope

| Item | Path | Status | Notes |
|------|------|------|------|
| Agent workspaces | `workspaces/` | ✅ backed up | Per-user agent data |
| Global config | `config.json` | ❌ wrong path | Should be `system/config.json` |
| Secrets directory | `secrets/` | ✅ backed up | Sensitive material (optional) |
| Skill pool | `skill_pool/` | ✅ backed up | Skill configs |

### 1.2 Missing critical data

#### 🔴 Critical data (must back up)

| File | Path | Notes |
|------|------|------|
| `users.json` | `system/users.json` | User account data |
| `permissions.json` | `system/permissions.json` | Permission config |
| `auth.json` | `system/auth.json` | Auth config |
| `config.json` | `system/config.json` | Global config |
| `user_system.db` | `system/user_system.db` | User database (enterprise edition) |

#### 🟡 Important data (recommended)

| File | Path | Notes |
|------|------|------|
| `audit_logs.json` | `system/audit_logs.json` | Audit logs |
| `audit_chain.jsonl` | `system/audit_chain.jsonl` | Audit chain |
| `user_preferences.json` | `system/user_preferences.json` | User preferences |
| `token_usage_details.json` | `system/token_usage_details.json` | Token usage details |
| `global_defaults.json` | `system/global_defaults.json` | Global defaults |
| `input_guard_rules.yaml` | `system/input_guard_rules.yaml` | Input guard rules |
| `tool_guard.yaml` | `system/tool_guard.yaml` | Tool guard rules |
| `api_keys.json` | `system/api_keys.json` | API keys |

#### 🟢 Optional data

| File | Path | Notes |
|------|------|------|
| `heartbeat.json` | `system/heartbeat.json` | Heartbeat data |
| `skill_metrics.json` | `system/skill_metrics.json` | Skill metrics |
| `migration_report.json` | `system/migration_report.json` | Migration report |
| `templates/` | `system/templates/` | Templates directory |
| `evolution/` | `system/evolution/` | Evolution data |

---

## 2. Backup format design

### 2.1 ZIP internal structure

```
{backup_id}.zip
├── meta.json                    # Backup metadata
├── data/
│   ├── config.json              # Global config (from system/config.json)
│   ├── workspaces/              # Agent workspaces
│   │   ├── {agent_id}/
│   │   │   ├── chats.json
│   │   │   ├── config.json
│   │   │   ├── files/
│   │   │   └── ...
│   │   └── ...
│   ├── secrets/                 # Secrets directory (optional)
│   │   └── .master_key
│   ├── skill_pool/              # Skill pool
│   │   └── {skill_name}/
│   │       └── config.json
│   ├── system/                  # 🆕 System data directory
│   │   ├── users.json           # User accounts
│   │   ├── permissions.json     # Permission config
│   │   ├── auth.json            # Auth config
│   │   ├── audit_logs.json      # Audit logs
│   │   ├── user_preferences.json
│   │   ├── token_usage_details.json
│   │   ├── global_defaults.json
│   │   ├── input_guard_rules.yaml
│   │   ├── tool_guard.yaml
│   │   ├── api_keys.json        # May not exist
│   │   └── .secret/             # Secrets subdirectory
│   │       └── ...
│   └── token_usage.json         # 🆕 Token statistics
```

### 2.2 Metadata format (meta.json)

```json
{
  "id": "coapis-1-20260713043000-abc12345",
  "name": "Production backup",
  "description": "Weekly automatic backup",
  "created_at": "2026-07-13T04:30:00Z",
  "version": "2",
  "scope": {
    "include_agents": true,
    "include_global_config": true,
    "include_secrets": false,
    "include_skill_pool": true,
    "include_system": true,
    "include_token_usage": true
  },
  "agent_count": 25,
  "coapis_version": "0.9.12",
  "system_info": {
    "os": "Linux",
    "python_version": "3.11.0",
    "backup_tool_version": "2"
  },
  "file_stats": {
    "workspaces": {
      "files": 1234,
      "size": 567890
    },
    "system": {
      "files": 15,
      "size": 12345
    }
  }
}
```

### 2.3 Version compatibility

| Version | Notes |
|------|------|
| `1` | Original version (no system directory) |
| `2` | New version (includes system directory and token_usage) |

**Backward compatibility**:
- A version `2` backup can be read by version `1` restore code
- A version `1` backup can be read by version `2` restore code
- At restore time, the actual files present in the backup decide what is restored

---

## 3. Restore strategy design

### 3.1 Restore modes

#### Mode 1: Full (complete replacement)

**Use cases**: migration to a new server, disaster recovery

**Behavior**:
1. **system/ directory**: direct replacement
   - `users.json` → overwrite
   - `permissions.json` → overwrite
   - `auth.json` → overwrite
   - `config.json` → overwrite
   - Other files → overwrite

2. **workspaces/ directory**:
   - Delete existing workspaces
   - Restore the workspaces from the backup

3. **skill_pool/ directory**:
   - Delete the existing skill pool
   - Restore the skill pool from the backup

4. **secrets/ directory** (if included):
   - Prompt the user for confirmation
   - Overwrite existing secrets

#### Mode 2: Custom (selective restore)

**Use cases**: partial restore, data merging

**Behavior**:

1. **system/ directory**: intelligent merge

| File | Merge strategy |
|------|----------|
| `users.json` | **Merge**: keep existing users, update users present in the backup, add users unique to the backup |
| `permissions.json` | **Merge**: keep existing permissions, update permissions from the backup |
| `auth.json` | **Replace**: auth config is usually global |
| `config.json` | **Merge**: keep `agents.profiles`, overwrite other fields from the backup |
| `audit_logs.json` | **Append**: keep existing logs, append new logs from the backup (deduplicated by timestamp) |
| `token_usage_details.json` | **Merge**: keep existing data, append new data from the backup (deduplicated by timestamp) |
| `user_preferences.json` | **Merge**: merge by user ID |
| `global_defaults.json` | **Replace**: global defaults |
| `input_guard_rules.yaml` | **Replace**: input guard rules |
| `tool_guard.yaml` | **Replace**: tool guard rules |
| `api_keys.json` | **Merge**: merge by key ID |

2. **workspaces/ directory**:
   - Restore only the agents listed in `agent_ids`
   - Other agents stay untouched

3. **skill_pool/ directory**:
   - Restore only skills present in the backup
   - Existing skills stay untouched

### 3.2 Merge algorithms

#### users.json merge algorithm

```python
def merge_users(local: list, backup: list) -> list:
    """Merge user lists.

    Strategy:
    1. username is the primary key
    2. Keep users unique to local
    3. Update users present in the backup (backup wins)
    4. Add users unique to the backup
    """
    local_map = {u["username"]: u for u in local}
    backup_map = {u["username"]: u for u in backup}

    result = {}

    # Keep local-only users
    for username, user in local_map.items():
        if username not in backup_map:
            result[username] = user

    # Update/add backup users
    for username, user in backup_map.items():
        result[username] = user

    return list(result.values())
```

#### audit_logs.json merge algorithm

```python
def merge_audit_logs(local: list, backup: list) -> list:
    """Merge audit logs.

    Strategy:
    1. Deduplicate by timestamp
    2. Keep all log entries
    3. Sort by timestamp
    """
    seen = set()
    result = []

    for entry in local + backup:
        ts = entry.get("timestamp")
        if ts and ts not in seen:
            seen.add(ts)
            result.append(entry)

    return sorted(result, key=lambda x: x.get("timestamp", ""))
```

### 3.3 Conflict handling

| Conflict type | Resolution |
|----------|----------|
| User ID conflict | Backup wins (overwrites local) |
| Agent ID conflict | Backup wins (overwrites local) |
| Secret conflict | Prompt the user to choose (keep local / use backup / merge) |
| Config field conflict | Decided by `mode` (full replaces, custom merges) |

---

## 4. Post-restore refresh mechanism

### 4.1 Components that need refreshing

| Component | Refresh method | Trigger |
|------|----------|----------|
| **User system** | Reload `users.json` | `include_system` restored |
| **Permission system** | Reload `permissions.json` | `include_system` restored |
| **Global config** | Reload `config.json` | `include_global_config` restored |
| **Secret store** | Reload `.master_key` | `include_secrets` restored |
| **Agent workspaces** | Restart affected agents | `include_agents` restored |
| **Skill pool** | Reload skill configs | `include_skill_pool` restored |
| **Token statistics** | Reload `token_usage.json` | `include_token_usage` restored |

### 4.2 Refresh implementation

```python
async def refresh_after_restore(scope: BackupScope) -> None:
    """Refresh components after a restore."""

    # 1. Refresh the user system
    if scope.include_system:
        # Reload user data
        from coapis.user_system.database import reload_all
        reload_all()

        # Reload permissions
        from coapis.security.permissions import reload_permissions
        reload_permissions()

        # Reload auth config
        from coapis.security.auth import reload_auth_config
        reload_auth_config()

    # 2. Refresh global config
    if scope.include_global_config:
        from coapis.config.utils import reload_config
        reload_config()

    # 3. Refresh secrets
    if scope.include_secrets:
        from coapis.security.secret_store import reload_master_key_from_disk
        reload_master_key_from_disk()

    # 4. Refresh agent workspaces
    if scope.include_agents:
        # Restart all agents
        from coapis.app.multi_agent_manager import multi_agent_manager
        await multi_agent_manager.restart_all()

    # 5. Refresh the skill pool
    if scope.include_skill_pool:
        from coapis.skills.skill_pool import reload_skill_pool
        reload_skill_pool()

    # 6. Refresh token statistics
    if scope.include_token_usage:
        from coapis.app.routers.token_usage import reload_token_usage
        reload_token_usage()
```

### 4.3 Refresh order

```
1. Secret store (other components depend on it)
   ↓
2. Global config (other components depend on it)
   ↓
3. User system + permissions (auth-related)
   ↓
4. Skill pool (agents may depend on it)
   ↓
5. Agent workspaces (restart last)
   ↓
6. Token statistics (independent component)
```

---

## 5. Implementation plan

### 5.1 Files to change

| File | Change |
|------|----------|
| `backup/models.py` | Add `include_system`, `include_token_usage` fields |
| `backup/_utils/constants.py` | Add `PREFIX_SYSTEM`, `PREFIX_TOKEN_USAGE` constants |
| `backup/_ops/create_helpers.py` | Add `add_system_dir()`, `add_token_usage()` functions |
| `backup/_ops/create.py` | Call the new backup functions |
| `backup/_ops/restore_helpers.py` | Add `restore_system_dir()`, merge algorithms |
| `backup/_ops/restore.py` | Call the new restore functions, implement the refresh mechanism |
| `constant.py` | Add `TOKEN_USAGE_FILE` constant |

### 5.2 Test cases

1. **Backup tests**
   - Full backup
   - Selective backup (system only)
   - Verify backup file structure

2. **Restore tests**
   - Full-mode restore
   - Custom-mode restore
   - Merge algorithm tests (user conflicts, log dedup)

3. **Refresh tests**
   - Verify each component reloads correctly
   - Verify agents restart correctly
   - Verify user login works

### 5.3 Compatibility guarantees

- New versions can restore old-version backups
- When an old-version backup lacks the system directory, system restore is skipped
- The metadata version number drives compatibility decisions

---

## 6. Security considerations

### 6.1 Sensitive data handling

| Data | Handling |
|------|----------|
| `secrets/.master_key` | Not backed up by default; must be enabled explicitly |
| `auth.json` | Backed up by default, but contains sensitive material |
| `api_keys.json` | Backed up by default, but contains sensitive material |

### 6.2 Backup file permissions

- Backup file permissions: `0600` (owner read/write only)
- Backup directory permissions: `0700` (owner access only)

### 6.3 Pre-restore validation

- Verify backup file integrity
- Verify backup version compatibility
- Verify signatures (optional)

---

## 7. Error handling

### 7.1 Backup errors

| Error | Handling |
|------|------|
| Disk space insufficient | Check upfront, prompt the user |
| File permission error | Skip the file, log a warning |
| File in use | Retry 3 times, skip on failure |

### 7.2 Restore errors

| Error | Handling |
|------|------|
| Backup file corrupted | Refuse restore, prompt the user |
| Version incompatible | Refuse restore, prompt the user |
| Failure mid-restore | Roll back to the temp directory; never pollute production |
| Refresh failure | Log the error, prompt the user to restart manually |

### 7.3 Atomicity guarantee

```
1. Extract to a temp directory
2. Verify integrity
3. Perform merge/replace operations
4. Refresh components
5. Clean up the temp directory
```

If any step fails, roll back to the state before step 1.

---

# Part II: User-Level Backup & Restore

## 1. User data scope analysis

### 1.1 User workspace structure

```
workspaces/{username}/
├── agent.json              # Agent config
├── config.json             # User config
├── skill.json              # Skill config
├── mcp_installed.json      # MCP install records
│
├── chat/                   # Chat records
│   └── chats.json
├── chats/                  # Chat records (alternate location)
│   └── chats.json
├── sessions/               # Session data
│   └── {session_id}.json
├── dialog/                 # Dialog records (JSONL)
│   └── {date}.jsonl
├── history.db              # History database
│
├── files/                  # User-uploaded files
│   └── {file_name}
├── uploads/                # Upload directory
│
├── memory/                 # Memory files
│   └── {date}.md
├── MEMORY.md               # Long-term memory
│
├── skills/                 # Skills directory
│   └── {skill_name}/
│       └── config.json
│
├── crons/                  # Scheduled jobs
│   └── jobs.json
│
├── workflows/              # Workflows
├── knowledge_flow/         # Knowledge flow
├── evolution/              # Evolution data
│
├── PROFILE.md              # User profile
├── AGENTS.md               # Agent instructions
├── SOUL.md                 # Soul file
├── BOOTSTRAP.md            # Bootstrap file
│
├── backups/                # User backup directory
├── tmp/                    # Temp files
├── downloads/              # Downloaded files
└── tool_results/           # Tool results
```

### 1.2 Data classification and backup strategy

#### 🔴 Core data (must back up)

| Data | Path | Notes |
|------|------|------|
| Agent config | `agent.json` | Agent definition |
| User config | `config.json` | User settings |
| Skill config | `skill.json` | Skill list |
| Chat records | `chat/chats.json` | Chat sessions |
| Session data | `sessions/*.json` | Session state |
| Uploaded files | `files/` | User files |

#### 🟡 Important data (recommended)

| Data | Path | Notes |
|------|------|------|
| Dialog records | `dialog/*.jsonl` | Full dialogs |
| Memory files | `memory/`, `MEMORY.md` | Agent memory |
| Skills directory | `skills/` | Custom skills |
| Scheduled jobs | `crons/jobs.json` | Cron jobs |
| MCP installs | `mcp_installed.json` | MCP config |

#### 🟢 Optional data

| Data | Path | Notes |
|------|------|------|
| Workflows | `workflows/` | Workflow configs |
| Knowledge flow | `knowledge_flow/` | Knowledge flow data |
| Evolution data | `evolution/` | Evolution records |
| Personalization files | `PROFILE.md`, `AGENTS.md`, `SOUL.md` | User customization |
| Bootstrap files | `BOOTSTRAP.md`, `.bootstrap_state` | Bootstrap config |

#### ⚪ Not backed up

| Data | Path | Reason |
|------|------|------|
| Temp files | `tmp/` | Regenerable |
| Tool results | `tool_results/` | Regenerable |
| Downloads | `downloads/` | Transient cache |
| History database | `history.db` | Rebuildable from other data |

---

## 2. User backup format design

### 2.1 ZIP internal structure

```
user-backup-{username}-{timestamp}.zip
├── meta.json                    # Backup metadata
├── agent.json                   # Agent config
├── config.json                  # User config
├── skill.json                   # Skill config
├── mcp_installed.json           # MCP install records (optional)
│
├── chat/
│   └── chats.json
├── sessions/
│   └── {session_id}.json
├── dialog/
│   └── {date}.jsonl
│
├── files/                       # User files
│   └── {file_name}
│
├── memory/
│   └── {date}.md
├── MEMORY.md
│
├── skills/                      # Skills directory
│   └── {skill_name}/
│
├── crons/
│   └── jobs.json
│
├── workflows/                   # Optional
├── knowledge_flow/              # Optional
├── evolution/                   # Optional
│
├── PROFILE.md
├── AGENTS.md
└── SOUL.md
```

### 2.2 Metadata format (meta.json)

```json
{
  "id": "user-backup-admin-20260713043000",
  "type": "user_backup",
  "username": "admin",
  "name": "My backup",
  "description": "Manual backup",
  "created_at": "2026-07-13T04:30:00Z",
  "version": "1",
  "scope": {
    "include_chats": true,
    "include_files": true,
    "include_memory": true,
    "include_skills": true,
    "include_crons": true,
    "include_workflows": false,
    "include_knowledge_flow": false,
    "include_evolution": false
  },
  "stats": {
    "chats": 10,
    "files": 25,
    "skills": 3,
    "size_bytes": 12345678
  },
  "coapis_version": "0.9.12"
}
```

---

## 3. User restore strategy design

### 3.1 Restore modes

#### Mode 1: Full restore

**Behavior**: delete existing data, restore the backup completely

**Use cases**:
- User migrating to a new account
- Data corruption requiring recovery
- Rolling back to a previous state

**Flow**:
```
1. Validate the backup file
2. Clear the existing workspace (keep the backups/ directory)
3. Extract the backup into the workspace
4. Verify the restore result
5. Refresh agent state
```

#### Mode 2: Merge restore

**Behavior**: keep existing data, merge backup data in

**Use cases**:
- Merging data from multiple devices
- Selectively restoring part of the data

**Merge strategies**:

| Data type | Merge strategy |
|----------|----------|
| Chat records | **Append**: keep existing chats, append new chats from the backup (dedup by chat_id) |
| Session data | **Overwrite**: backup wins |
| Files | **Keep existing**: existing files win, only add files that do not exist |
| Memory | **Merge**: merge by date, keep all memories |
| Skills | **Merge**: merge by skill name, backup wins |
| Scheduled jobs | **Append**: dedup by job ID |

### 3.2 Conflict handling

| Conflict type | Resolution |
|----------|----------|
| chat_id conflict | Keep existing (the user may be using it) |
| File name conflict | Keep the existing file |
| Skill name conflict | Backup wins (the user explicitly chose to restore) |
| Session ID conflict | Backup wins |

### 3.3 Post-restore refresh

```python
async def refresh_user_workspace(username: str) -> None:
    """Refresh the user workspace after a restore."""

    # 1. Reload agent config
    from coapis.agents.agent_loader import reload_agent_config
    reload_agent_config(username)

    # 2. Reload skills
    from coapis.skills.skill_manager import reload_skills
    reload_skills(username)

    # 3. Reload scheduled jobs
    from coapis.crons.cron_manager import reload_crons
    reload_crons(username)

    # 4. Reload MCP config
    from coapis.mcp.mcp_manager import reload_mcp
    reload_mcp(username)

    # 5. Invalidate the chat cache
    from coapis.chat.chat_manager import invalidate_cache
    invalidate_cache(username)
```

---

## 4. API design

### 4.1 User backup API

#### Create backup

```http
POST /api/user/backups
Content-Type: application/json

{
  "name": "My backup",
  "description": "Manual backup",
  "scope": {
    "include_chats": true,
    "include_files": true,
    "include_memory": true,
    "include_skills": true,
    "include_crons": true
  }
}
```

**Response**:
```json
{
  "id": "user-backup-admin-20260713043000",
  "name": "My backup",
  "created_at": "2026-07-13T04:30:00Z",
  "download_url": "/api/user/backups/user-backup-admin-20260713043000/download"
}
```

#### List backups

```http
GET /api/user/backups
```

**Response**:
```json
[
  {
    "id": "user-backup-admin-20260713043000",
    "name": "My backup",
    "created_at": "2026-07-13T04:30:00Z",
    "size": 12345678,
    "scope": { ... }
  }
]
```

#### Download backup

```http
GET /api/user/backups/{backup_id}/download
```

**Response**: ZIP file download

#### Upload / import backup

```http
POST /api/user/backups/import
Content-Type: multipart/form-data

file: {backup.zip}
```

#### Restore backup

```http
POST /api/user/backups/{backup_id}/restore
Content-Type: application/json

{
  "mode": "merge",  // or "full"
  "scope": {
    "include_chats": true,
    "include_files": true,
    "include_memory": true
  }
}
```

#### Delete backup

```http
DELETE /api/user/backups/{backup_id}
```

### 4.2 Access control

| API | Permission |
|-----|------|
| Create backup | The user themself |
| List backups | The user themself |
| Download backup | The user themself |
| Import backup | The user themself |
| Restore backup | The user themself |
| Delete backup | The user themself |

**Implementation**:
- API paths carry the user identity (taken from the JWT token)
- Users can only operate on their own backup data
- Admins can view but not operate on user backups

---

## 5. Storage design

### 5.1 Storage location

```
workspaces/{username}/backups/
├── user-backup-admin-20260713043000.zip
├── user-backup-admin-20260714053000.zip
└── ...
```

### 5.2 Storage limits

| Limit | Default | Notes |
|--------|--------|------|
| Single backup size | 500 MB | Prompt the user to clean files when exceeded |
| Backup count | 10 | Prompt to delete old backups when exceeded |
| Retention | 30 days | Configurable |

### 5.3 Automatic cleanup

```python
async def cleanup_old_backups(username: str, max_count: int = 10) -> None:
    """Clean up old backups."""
    backups_dir = WORKSPACES_DIR / username / "backups"
    backups = sorted(backups_dir.glob("user-backup-*.zip"))

    while len(backups) > max_count:
        oldest = backups.pop(0)
        oldest.unlink()
        logger.info(f"Deleted old backup: {oldest.name}")
```

---

## 6. Security considerations

### 6.1 Data isolation

- Users can access only their own backups
- Backup files live inside the user's workspace
- Download links carry a temporary token valid for 1 hour

### 6.2 Sensitive data

| Data | Handling |
|------|----------|
| Chat records | Contain user dialogs; require user confirmation for download |
| Files | User-uploaded files, backed up as-is |
| MCP config | May contain API keys; prompt the user |

### 6.3 Transport security

- Download links use HTTPS
- End-to-end encryption supported (optional)

---

## 7. Relationship to system backups

### 7.1 Comparison

| Dimension | System backup | User backup |
|------|----------|----------|
| **Operator** | Admin | Ordinary user |
| **Scope** | Whole system | Single user |
| **Storage location** | `{WORKING_DIR}/.backups/` | `{WORKSPACES_DIR}/{username}/backups/` |
| **Permission** | `admin:admin` | The user themself |
| **Includes system config** | ✅ | ❌ |
| **Includes other users' data** | ✅ | ❌ |
| **Downloadable** | ✅ | ✅ |
| **Import/export** | ✅ | ✅ |

### 7.2 How they work together

1. **System backups may include user backups**
   - When creating a system backup, you can choose whether to include users' personal backups
   - Not included by default (avoids duplication)

2. **User data restore priority**
   - When both a system backup and a user backup exist
   - The user backup wins (more recent, more precise)

3. **Migration scenario**
   - User exports their own backup → imports into the new system
   - Or the admin restores a system backup

---

## 8. Implementation plan

### 8.1 User-level backup

#### New files

| File | Notes |
|------|------|
| `server/coapis/user_backup/models.py` | User backup data models |
| `server/coapis/user_backup/operations.py` | Backup/restore operations |
| `server/coapis/app/routers/user_backups.py` | User backup API |
| `client/src/pages/User/Backups/` | User backup pages |

#### Modified files

| File | Change |
|------|----------|
| `server/coapis/app/_app.py` | Register the user backup router |
| `client/src/layouts/Sidebar.tsx` | Add the user backup menu item |

### 8.2 System-administration backup

#### Modified files

| File | Change |
|------|----------|
| `backup/models.py` | Add `include_system`, `include_token_usage` |
| `backup/_utils/constants.py` | Add `PREFIX_SYSTEM`, `PREFIX_TOKEN_USAGE` |
| `backup/_ops/create_helpers.py` | Add `add_system_dir()`, `add_token_usage()` |
| `backup/_ops/restore_helpers.py` | Add merge algorithms |
| `backup/_ops/restore.py` | Implement restore and the refresh mechanism |

### 8.3 Test plan

#### User backup tests

1. Create backups (various scope combinations)
2. Download backups
3. Import backups
4. Full-mode restore
5. Merge-mode restore
6. Delete backups
7. Automatic cleanup tests

#### System backup tests

1. Backups include the system directory
2. Restore the system directory
3. Merge algorithm tests
4. Refresh mechanism tests

---

## 9. Implementation status

### 9.1 Phase 1 (system administration) ✅ done

| Task | Status | Notes |
|------|------|------|
| Fix config.json path error | ✅ | `SYSTEM_DIR/config.json` |
| Add system directory backup | ✅ | Users, permissions, audit, and other critical data |
| Implement post-restore refresh | ✅ | Cache clear + agent restart |

**Files changed**:
- `server/coapis/backup/models.py`
- `server/coapis/backup/_utils/constants.py`
- `server/coapis/backup/_ops/create_helpers.py`
- `server/coapis/backup/_ops/restore_helpers.py`
- `server/coapis/backup/_ops/restore.py`

**Backup version**: `1` → `2`

### 9.2 Phase 2 (user level) 📋 planned

> **Note**: user-level backup and restore is planned as an **enterprise-edition feature**; the open-source edition does not implement it for now.

**Enterprise edition plan**:
- User personal backup creation/download/import
- Selective restore of user data
- Merge restore strategies
- Storage limits and automatic cleanup

**Technical groundwork**:
- Design complete (see Part II of this document)
- Implementation path defined
- Requires the enterprise-edition licensing mechanism

---

## 10. Summary

### Implemented (open-source edition)

✅ Complete system-administration backup and restore
- Backup: workspaces, system, secrets, skill_pool, token_usage
- Restore: Full (replace) / Custom (merge) modes
- Refresh: components refresh automatically after restore

### Planned (enterprise edition)

📋 User-level backup and restore
- User self-service backups
- Personal data export/import
- Cross-device data sync