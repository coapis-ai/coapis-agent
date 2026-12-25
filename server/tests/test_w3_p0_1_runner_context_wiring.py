"""W3 P0-1 接线锁：native 轨 runner 必须把运行参数写进 ContextVar。

背景：v1 react_agent 每请求 set_current_shell_command_timeout /
set_current_recent_max_bytes；native 轨（AgentRunner.query_handler）从未
设置 → shell_command_timeout 与 light_context 修剪在工具端恒回退默认值
（假旋钮）。本测试用 AST 锁死接线存在且时序正确（先 load_agent_config
再 set），防止再次漂移。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

RUNNER_PY = (
    Path(__file__).resolve().parents[1]
    / "coapis" / "app" / "runner" / "runner.py"
)

SETTERS = {
    "set_current_recent_max_bytes",
    "set_current_shell_command_timeout",
}


def _get_query_handler() -> ast.AsyncFunctionDef:
    tree = ast.parse(RUNNER_PY.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "query_handler":
            return node
    raise AssertionError("query_handler not found in runner.py")


def test_run_params_setters_wired_in_query_handler():
    fn = _get_query_handler()
    called = {
        n.func.id
        for n in ast.walk(fn)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    assert SETTERS <= called, (
        f"query_handler 未接线运行参数 ContextVar，缺: {SETTERS - called}"
    )


def test_run_params_setters_after_agent_config_load():
    """时序锁：setters 必须出现在 load_agent_config 之后（要用它的值）。"""
    fn = _get_query_handler()
    load_lines = [
        n.lineno
        for n in ast.walk(fn)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "load_agent_config"
    ]
    set_lines = [
        n.lineno
        for n in ast.walk(fn)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id in SETTERS
    ]
    assert load_lines and set_lines
    assert min(set_lines) > min(load_lines), (
        "setters 必须先加载 agent_config 再调用（否则拿到空配置）"
    )


def test_run_params_wiring_is_tolerant():
    """容错锁：接线块必须包在 try/except 里（旧配置缺字段不炸请求）。"""
    fn = _get_query_handler()
    for n in ast.walk(fn):
        if isinstance(n, ast.Try):
            body_names = {
                x.func.id
                for stmt in n.body
                for x in ast.walk(stmt)
                if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)
            }
            if SETTERS & body_names:
                return  # 找到包含 setters 的 try 块
    pytest.fail("运行参数接线未包 try/except，缺字段会炸请求")