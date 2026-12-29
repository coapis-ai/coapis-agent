# -*- coding: utf-8 -*-
"""Channel dependency registry.

Each channel declares its optional PyPI packages. When a channel is
enabled but the import fails, the ChannelManager will attempt to
install the missing packages on-demand.

Format: { channel_key: [package_spec, ...] }

package_spec can be:
  - "package_name" — latest version
  - "package_name>=1.0.0" — version constraint
  - "package_name[extra]>=1.0.0" — extras + constraint
"""

# ── Channel → required PyPI packages ──

CHANNEL_DEPENDENCIES: dict[str, list[str]] = {
    # ── Enterprise messaging ──
    "wecom": ["wecom-aibot-python-sdk>=1.0.0"],
    "dingtalk": [
        "dingtalk-stream",
        "alibabacloud_dingtalk",
        "alibabacloud_tea_openapi",
        "alibabacloud_tea_util",
    ],
    "feishu": ["lark-oapi>=1.2.0"],
    "weixin": ["wechatpy>=1.8.18"],

    # ── Open protocols ──
    "discord": ["discord.py>=2.3.0"],
    "telegram": ["python-telegram-bot>=21.0"],
    "matrix": ["matrix-nio>=0.22.0"],
    # 2026-12-27 实测修正：以下三频道原声明的 PyPI 包根本不存在
    # （mattermostdriver / napcat-api / pygobot），且实现从未 import——
    # 纯幽灵声明，装不上还让状态面板永远报缺。实现实际只用核心依赖：
    # mattermost→httpx+websockets、qq→aiohttp+websocket-client、
    # onebot→aiohttp（均已在 requirements.txt）。
    "mattermost": [],
    "qq": [],
    "onebot": [],

    # ── Voice / SIP ──
    "voice": ["twilio>=9.0.0"],
    "sip": ["pyvoip>=0.5.0"],

    # ── MQTT / IoT ──
    "mqtt": ["paho-mqtt>=2.0.0"],

    # ── iMessage (macOS only) ──
    # 2026-12-27 实测修正：pyatv 是 Apple TV 媒体库，与 iMessage 无关且
    # 实现从未 import（纯 stdlib：sqlite3 等）。原声明为幽灵依赖。
    "imessage": [],

    # ── Huawei Cloud XiaoYi ──
    "xiaoyi": [],

    # ── Console ──
    "console": [],
}

# ── Common transitive dependencies shared across many channels ──
# These are safe to install unconditionally if missing.
SHARED_DEPENDENCIES: list[str] = [
    "aiohttp>=3.9.0",
    "httpx>=0.27.0",
]


def get_channel_dependencies(channel_key: str) -> list[str]:
    """Return the list of PyPI packages required by a channel.

    Args:
        channel_key: Channel key (e.g. 'wecom', 'discord').

    Returns:
        List of package specifiers (e.g. ['wecom-aibot-python-sdk>=1.0.0']).
        Returns empty list if channel has no optional dependencies.
    """
    return CHANNEL_DEPENDENCIES.get(channel_key, [])
