"""Tests for content-level shell side-effect detection."""

from coapis.security.tool_guard.content_guard import evaluate_shell_content
from coapis.security.tool_guard.unified_engine import UnifiedToolGuardEngine


def _decision(command: str):
    return evaluate_shell_content(command)


def test_read_only_pipeline_is_allowed():
    assert _decision("grep TODO . | sort | head -20").action == "allow"
    assert _decision("sed -n 1p /etc/passwd").action == "allow"
    assert _decision("find . -name '*.py'").action == "allow"
    assert _decision("cat /dev/null").action == "allow"


def test_quoted_operators_do_not_trigger_false_positive():
    assert _decision("grep '> TODO' notes.txt").action == "allow"
    assert _decision("grep 'a && rm' notes.txt").action == "allow"


def test_write_side_effects_require_confirm():
    side_effects = [
        "sed -i s/a/b/ file",
        "awk 'BEGIN{print 1 > \"/tmp/file\"}'",
        "find . -delete",
        "echo secret > /tmp/secret",
        "cat notes.txt && rm notes.txt",
    ]
    for command in side_effects:
        assert _decision(command).action == "confirm", command


def test_engine_promotes_nominally_readonly_shell_write_to_confirm():
    engine = UnifiedToolGuardEngine()
    result = engine.process_command(
        "execute_shell_command",
        {"command": "find . -delete"},
    )
    assert result["action"] == "confirm"
    assert "TOOL_CMD_CONTENT_WRITE" in {
        rule["id"] for rule in result.get("matched_rules", [])
    }


def test_engine_keeps_readonly_shell_command_allowed():
    engine = UnifiedToolGuardEngine()
    result = engine.process_command(
        "execute_shell_command",
        {"command": "grep TODO ."},
    )
    assert result["action"] == "allow"
