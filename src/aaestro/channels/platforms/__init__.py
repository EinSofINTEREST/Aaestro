"""Platform adapters — one adapter per channel declaration.

플랫폼 adapter. 채널 선언 하나가 adapter 하나를 돈다. ``ADAPTERS`` 는 선언의 ``spec.platform`` →
adapter 생성 함수다 — 생성 함수는 선언과 해석된 자격 (``{"bot": 값, "app": 값}``) 을 받는다.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from aaestro.channels.platforms.base import Adapter
from aaestro.channels.platforms.slack import slack_adapter
from aaestro.channels.platforms.telegram import telegram_adapter
from aaestro.core.channel import ChannelManifest

AdapterFactory = Callable[[ChannelManifest, Mapping[str, str]], Adapter]

ADAPTERS: Mapping[str, AdapterFactory] = {"slack": slack_adapter, "telegram": telegram_adapter}
