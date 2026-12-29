# Approval Feature Debugging Guide

## Problem Description

User reports:
1. The AI shows "waiting for approval", but no approval dialog pops up on the page
2. The input box cannot send (the button is in a paused state)

## Debug Logs Added

Detailed logs have been added in `server/coapis/app/routers/console.py`:

```python
# View the log output of the /console/push-messages API
[PUSH MESSAGES] Total pending approvals: X
[PUSH MESSAGES] list_pending_by_session(session_id) returned Y results
[PUSH MESSAGES] get_pending_by_root_session(session_id) returned Z results
```

## Debugging Steps

### 1. Check Backend Logs

After running the command, check the backend logs:

```bash
docker logs coapis-server 2>&1 | grep "PUSH MESSAGES\|Tool.*requires approval"
```

**Expected output**:
```
Tool 'execute_bash' requires approval... Creating pending approval...
[PUSH MESSAGES] Total pending approvals: 1
[PUSH MESSAGES] list_pending_by_session(550e8400...) returned 0 results
[PUSH MESSAGES] get_pending_by_root_session(550e8400...) returned 1 results
```

### 2. Check Frontend Polling

Open the browser console and check:

```javascript
// Check window.currentSessionId
console.log("window.currentSessionId:", window.currentSessionId);

// Check approvals state
console.log("approvals:", approvals);
```

### 3. Manually Test the API

```bash
# Replace SESSION_ID with the actual session ID
curl "http://localhost:4208/api/console/push-messages?session_id=SESSION_ID"
```

## Possible Causes

### Cause 1: Session ID Mismatch

**Symptoms**:
```
[PUSH MESSAGES] list_pending_by_session(console:admin) returned 0 results
[PUSH MESSAGES] get_pending_by_root_session(console:admin) returned 0 results
```

**Cause**: The session_id passed by the frontend does not match the ID used by the backend when creating the approval.

**Solution**: Check whether `window.currentSessionId` is set correctly.

### Cause 2: Approval Creation Failed

**Symptoms**:
```
Tool 'execute_bash' requires approval...
# but no subsequent log lines
```

**Cause**: The ApprovalService was not initialized correctly, or approval creation failed.

### Cause 3: Frontend Not Polling Correctly

**Symptoms**: Backend logs show pending approvals, but the frontend does not display them.

**Cause**: `ConsolePollService` was not started, or the polling interval is too long.

## Temporary Solutions

### Option 1: Lower the Tool Approval Level

Modify `system/tool_guard.json`:

```json
{
  "execution_level": "guard",  // changed from "approve" to "guard"
  "rules": {
    "shell": {
      "severity": "medium",  // changed from "high" to "medium"
      "patterns": []
    }
  }
}
```

### Option 2: Disable Tool Approval (Testing Only)

Modify `system/tool_guard.json`:

```json
{
  "execution_level": "off"  // disable approval entirely
}
```

### Option 3: Manually Approve Commands

Type in the chat:

```
/approve
```

## Suggestions for Skill Command Optimization

### Problem: Skill Commands Also Require Approval

Currently all commands require approval, including predefined commands coming from skills.

### Suggested Solutions:

**1. Add a Skill Command Whitelist**

In `server/coapis/agents/tool_guard_mixin.py`:

```python
# Check whether the command comes from a trusted skill
tool_input = tool_call.get("input", {})
command = tool_input.get("command", "")

# Commands that install skill dependencies can be auto-approved
SKILL_WHITELIST_COMMANDS = [
    "pip install",
    "pip3 install",
    "npm install",
    "yarn add",
]

if any(cmd in command for cmd in SKILL_WHITELIST_COMMANDS):
    # Auto-approve
    return None
```

**2. Add Skill Markers**

Add metadata when a skill invokes a tool:

```python
tool_input = {
    "command": "pip install python-docx",
    "_skill_source": "document_writer",  # skill source
    "_trusted": True,  # mark as trusted
}
```

## Next Steps

1. **Collect logs**: reproduce the problem and check the backend log output
2. **Verify Session ID**: check whether the frontend and backend session_id match
3. **Test the API**: manually call the API and verify the returned data
4. **Submit an Issue**: attach the complete logs and submit an Issue

---

**Created**: 2026-07-13
**Related files**:
- `server/coapis/app/routers/console.py`
- `server/coapis/agents/tool_guard_mixin.py`
- `client/src/components/ApprovalCard/ApprovalCard.tsx`
