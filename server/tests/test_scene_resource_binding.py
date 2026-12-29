# -*- coding: utf-8 -*-
"""场景资源绑定（知识库/工具/MCP/模型）契约测试。

尺子：
* 未绑定资源 → 装配块必须为空串（行为与改造前逐字一致）；
* 绑定资源 → 块里必须出现"优先"语义与绑定名，知识库检索结果要带入；
* 检索器坏掉 → 静默降级为空，绝不抛异常阻断会话；
* runner 必须真的消费装配函数并把绑定写进 request_context（防断链）。
"""
import ast
import os
import sys

import pytest
import sqlalchemy as sa

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from coapis.foundation.db.models.scene import Scene  # noqa: E402
from coapis.foundation.scene_repository_sqlite import (  # noqa: E402
    SqliteSceneRepository,
)
from coapis.models.scene import SceneConfig  # noqa: E402
from coapis.services import scene_resources as sr  # noqa: E402


# --------------------------------------------------------------------------
# 数据层：绑定能存能取，且旧场景默认空值
# --------------------------------------------------------------------------
@pytest.fixture()
def repo(tmp_path):
    db = str(tmp_path / 'scenes.db')
    eng = sa.create_engine('sqlite:///' + db)
    Scene.__table__.create(eng)
    eng.dispose()
    return SqliteSceneRepository(db)


def test_binding_roundtrip(repo):
    cfg = SceneConfig(
        id='bind-1',
        name='绑定场景',
        skills=['pdf'],
        knowledge_bases=['公司制度库'],
        tools=['execute_shell_command'],
        mcp_servers=['oa'],
        model={'provider_id': 'p1', 'model': 'qwen3-max'},
    )
    repo.save_scene(cfg.model_dump())
    got = repo.get_scene('bind-1')
    assert got['knowledge_bases'] == ['公司制度库']
    assert got['tools'] == ['execute_shell_command']
    assert got['mcp_servers'] == ['oa']
    assert got['model'] == {'provider_id': 'p1', 'model': 'qwen3-max'}


def test_legacy_scene_defaults_empty(repo):
    """存量场景（没有绑定）读出来必须是空集合，不是 None。"""
    repo.save_scene(SceneConfig(id='old-1', name='老场景').model_dump())
    got = repo.get_scene('old-1')
    assert got['knowledge_bases'] == []
    assert got['tools'] == []
    assert got['mcp_servers'] == []
    assert got['model'] == {}


# --------------------------------------------------------------------------
# 装配块语义：优先、但不排他；无绑定则零注入
# --------------------------------------------------------------------------
def test_block_empty_when_unbound():
    text, stats = sr.assemble_scene_resources(
        query='随便问点什么',
        scene_name='普通场景',
        kb_names=[],
        tool_names=[],
        mcp_names=[],
        model_binding={},
    )
    assert text == ''
    assert stats['chars'] == 0


def test_block_prefers_but_not_exclusive():
    text, stats = sr.assemble_scene_resources(
        query='报销标准是多少',
        scene_name='财务助手',
        kb_names=['财务制度库'],
        tool_names=['read_file'],
        mcp_names=['oa'],
        model_binding={'provider_id': 'p1', 'model': 'm1'},
    )
    assert '优先' in text
    assert '但不限于' in text          # 用户硬要求：优先，不是排他
    assert '财务制度库' in text
    assert 'read_file' in text
    assert 'oa' in text
    assert text.startswith('<scene_resources>')
    # 模型绑定只记账、不进提示词：运行时不能按轮次换模型，不吹假承诺
    assert '指定模型' not in text
    assert stats['kb'] == 1


def test_kb_hits_are_injected():
    text = sr.build_scene_resource_block(
        '财务助手',
        ['财务制度库'],
        [],
        [],
        {},
        [{'source': 'knowledge', 'content': '差旅住宿标准 500 元/晚'}],
    )
    assert '500 元/晚' in text
    assert '优先采信' in text


def test_kb_without_hits_tells_agent_to_look_first():
    text = sr.build_scene_resource_block(
        '财务助手', ['财务制度库'], [], [], {}, [],
    )
    assert '未命中' in text
    assert '优先检索' in text


# --------------------------------------------------------------------------
# 检索降级：任何故障都不允许抛出到会话里
# --------------------------------------------------------------------------
class _BoomManager:
    def search_knowledge(self, query, category=None, limit=5):
        raise RuntimeError('db locked')


class _FakeManager:
    def __init__(self):
        self.calls = []

    def search_knowledge(self, query, category=None, limit=5):
        self.calls.append((query, limit))
        return [
            type('E', (), {
                'content': '第一条知识内容，足够长以通过注入长度门槛',
                'category': 'policy',
            })(),
            type('E', (), {
                'content': '第二条知识内容，足够长以通过注入长度门槛',
                'category': 'policy',
            })(),
        ][:limit]


def test_retrieve_degrades_silently():
    assert sr.retrieve_bound_knowledge('问题', ['库'], manager=_BoomManager()) == []


def test_retrieve_uses_query_and_limit():
    mgr = _FakeManager()
    hits = sr.retrieve_bound_knowledge('报销标准', ['库'], limit=2, manager=mgr)
    assert len(hits) == 2
    assert hits[0]['content'].startswith('第一条知识内容')
    assert mgr.calls[0][0] == '报销标准'


def test_no_query_no_retrieval():
    assert sr.retrieve_bound_knowledge('', ['库'], manager=_FakeManager()) == []


# --------------------------------------------------------------------------
# MCP 排序：绑定的排前面，其它一个都不能丢
# --------------------------------------------------------------------------
def test_order_by_binding_keeps_everything():
    class C:
        def __init__(self, name):
            self.name = name

    clients = [C('local'), C('oa'), C('erp')]
    ordered = sr.order_by_binding(clients, ['erp'])
    assert ordered[0].name == 'erp'
    assert {c.name for c in ordered} == {'local', 'oa', 'erp'}
    assert len(ordered) == 3


def test_order_by_binding_noop_without_binding():
    clients = ['a', 'b']
    assert sr.order_by_binding(clients, []) == ['a', 'b']


# --------------------------------------------------------------------------
# 反断链：runner 必须真的接线（AST 尺子）
# --------------------------------------------------------------------------
def _runner_tree():
    path = os.path.join(
        os.path.dirname(__file__), '..', 'coapis', 'app', 'runner', 'runner.py',
    )
    src = open(path, encoding='utf-8').read()
    return src, ast.parse(src)


def test_runner_wires_scene_resources():
    src, tree = _runner_tree()
    names = {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
    } | {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }
    assert 'assemble_scene_resources' in names
    assert 'order_by_binding' in names
    assert src.count('from ...services.scene_resources import') >= 1


def test_runner_publishes_bindings_to_request_context():
    src, _tree = _runner_tree()
    for key in (
        'scene_knowledge_bases',
        'scene_tools',
        'scene_mcp_servers',
        'scene_model',
    ):
        assert 'base_request_context["%s"]' % key in src, key
