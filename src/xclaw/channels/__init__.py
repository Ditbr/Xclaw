"""Interactive channels and the shared assistant engine."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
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


def __getattr__(name: str) -> Any:
    if name in {"AssistantService", "BaseChannelPlugin", "ChannelMessenger", "ChannelPlugin"}:
        module = "xclaw.channels.core"
    elif name in __all__:
        module = "xclaw.channels.feishu"
    else:
        raise AttributeError(name)
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value
