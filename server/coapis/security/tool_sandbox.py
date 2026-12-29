"""Tool execution sandbox - cross-platform path and command validation.

Enforces user workspace isolation:
- Users can ONLY access their own workspace directory
- System directories (system/, agents/) are NOT exposed
- Other users' workspaces are NOT accessible
"""

import os
import re
from pathlib import Path
from typing import Optional, Set
from dataclasses import dataclass


@dataclass
class SandboxResult:
    allowed: bool
    reason: str = ""
    resolved_path: Optional[str] = None


class ToolSandbox:
    """Cross-platform tool execution sandbox.

    Validates file paths and shell commands before execution.
    Works on Linux, macOS, and Windows.

    Security model:
    - Each user can only access their own workspace
    - System directories are internal-only, not exposed to users
    - Path traversal and symlink attacks are blocked
    """

    # Blocked path patterns (regex)
    BLOCKED_PATTERNS = [
        r"/etc/passwd",
        r"/etc/shadow",
        r"/root/",
        r"/home/[^/]+/\.ssh",
        r"\.env$",
        r"secret",
        r"private.*key",
    ]

    # Dangerous command patterns
    DANGEROUS_COMMANDS = [
        "rm -rf /",
        "dd if=",
        "mkfs",
        ":(){ :|:& };:",
        "chmod 777 /",
        "wget",
        "curl.*|sh",
        "python -c.*import os",
        "nc -",
        "netcat",
        "telnet",
        "rm -rf /*",
        "rm -rf ~",
        "mv / ",
    ]

    def __init__(self, username: str, workspace_dir: str):
        self.username = username
        self.workspace_dir = Path(workspace_dir).resolve()
        self.allowed_dirs = self._build_allowed_dirs()
        self._audit_logger = None

    def _get_audit_logger(self):
        """Lazy-load audit logger to avoid circular imports."""
        if self._audit_logger is None:
            try:
                from .audit_logger import SecurityAuditLogger
                self._audit_logger = SecurityAuditLogger.get_instance()
            except Exception:
                pass
        return self._audit_logger

    def _build_allowed_dirs(self) -> Set[Path]:
        """Build set of allowed directories.

        Only user workspace directories are allowed.
        System directories (system/, agents/) are NOT included.
        """
        dirs = {
            self.workspace_dir,
            self.workspace_dir / "files",
            self.workspace_dir / "chats",
        }
        # Temp directory — per-user, under workspace/files/tmp
        dirs.add(self.workspace_dir / "files" / "tmp")
        return dirs

    def check_path(self, path: str, operation: str = "read") -> SandboxResult:
        """Check if a file path is allowed.

        Args:
            path: File path to validate
            operation: read/write/execute/list

        Returns:
            SandboxResult with allowed status and reason
        """
        try:
            resolved = Path(path).resolve()
        except (OSError, ValueError) as e:
            self._log_path_check(path, operation, False, f"Invalid path: {e}")
            return SandboxResult(allowed=False, reason=f"Invalid path: {e}")

        path_str = str(resolved)

        # Check blocked patterns
        for pattern in self.BLOCKED_PATTERNS:
            if re.search(pattern, path_str, re.IGNORECASE):
                self._log_path_check(path_str, operation, False, f"Blocked pattern: {pattern}")
                return SandboxResult(
                    allowed=False,
                    reason=f"Blocked pattern: {pattern}",
                )

        # Check if path is within allowed directories
        for allowed_dir in self.allowed_dirs:
            try:
                resolved.relative_to(allowed_dir)
                return SandboxResult(allowed=True, resolved_path=path_str)
            except ValueError:
                continue

        # Path not in any allowed directory
        reason = f"Path {path_str} not in any allowed directory (user={self.username})"
        self._log_path_check(path_str, operation, False, reason)
        return SandboxResult(allowed=False, reason=reason)

    def check_command(self, command: str) -> SandboxResult:
        """Check if a shell command is safe.

        Args:
            command: Shell command to validate

        Returns:
            SandboxResult with allowed status and reason
        """
        cmd_lower = command.lower().strip()

        # Check dangerous patterns
        for dangerous in self.DANGEROUS_COMMANDS:
            if dangerous in cmd_lower:
                self._log_path_check(command, "execute", False, f"Dangerous command pattern: {dangerous}")
                return SandboxResult(
                    allowed=False,
                    reason=f"Dangerous command pattern: {dangerous}",
                )

        # Check path traversal to system dirs
        if "../" in command and any(
            sensitive in command for sensitive in ["/etc", "/root", "/home"]
        ):
            self._log_path_check(command, "execute", False, "Path traversal detected in command")
            return SandboxResult(
                allowed=False,
                reason="Path traversal detected in command",
            )

        return SandboxResult(allowed=True)

    def _log_path_check(self, path: str, operation: str, allowed: bool, reason: str):
        """Log path check result to audit logger."""
        logger = self._get_audit_logger()
        if logger:
            try:
                logger.log_path_check(
                    user=self.username,
                    path=str(path),
                    operation=operation,
                    allowed=allowed,
                    reason=reason,
                )
            except Exception:
                pass  # Don't let audit logging break the sandbox
