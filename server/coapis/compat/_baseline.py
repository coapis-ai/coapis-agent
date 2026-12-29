"""基线白名单：v1 环境下"与本迁移无关"的导入失败（缺可选依赖/上游包变更）。
这些项在 v2 侧失败时不计入回归；判定逻辑见 tests/test_as2_import_gate.py。"""
BASELINE_V1_IMPORT_ERRORS = {
    # 可选渠道依赖未安装（本迁移无关）
    "coapis/app/channels/dingtalk/channel.py",
    "coapis/app/channels/dingtalk/content_utils.py",
    "coapis/app/channels/dingtalk/handler.py",
    "coapis/app/channels/matrix/channel.py",
    "coapis/app/channels/telegram/channel.py",
    "coapis/app/channels/wecom/channel.py",
    # acp 上游包 API 变更（与本迁移无关）
    "coapis/agents/acp/server.py",
    "coapis/agents/acp/tool_adapter.py",
    # 注意：proactive_* 在 v1 侧因缺 browser_use 失败、在 v2 侧因缺 ReActAgent 失败。
    # 这里**不**列入基线，好让 v2 尺子暴露内核缺口（B2 的靶子），v1 侧的噪音靠 label 区分。
}
