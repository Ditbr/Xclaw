"""Interactive channels and the shared assistant engine."""

from xclaw.channels.core import (
    AssistantService,
    BaseChannelPlugin,
    ChannelMessenger,
    ChannelPlugin,
)
from xclaw.channels.feishu import (
    FeishuBotService,
    FeishuMessenger,
    build_answer_card,
    build_digest_card,
    build_note_card,
)

__all__ = [
    "AssistantService",
    "BaseChannelPlugin",
    "ChannelMessenger",
    "ChannelPlugin",
    "FeishuBotService",
    "FeishuMessenger",
    "build_answer_card",
    "build_digest_card",
    "build_note_card",
]
