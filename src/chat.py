"""メンションの会話: OpenAI Chat Completions への送信と、会話ごとの履歴.

会話は Discord の返信でつながる: 新しいメンションは新しい会話を始め、その会話のメッセージ (ユーザーの発言か
bot の返事) への返信だけが同じ会話を続ける. 別のチャンネルや無関係なメッセージへの返信が、ほかの人の会話
(添付した PDF を含む) を引き継がないため (#293 のレビュー).
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from . import chat_files

CHAT_URL = "https://api.openai.com/v1/chat/completions"


class ChatError(Exception):
    """API が断った (200 以外)."""


async def complete(messages: list[dict[str, Any]], *, token: str, model: str, reasoning_effort: str = "",
                   url: str | None = None) -> str:
    """履歴を送って返事を返す. 期限の来た PDF は送る前に履歴から外す (消えた file_id は会話ごと断られる)."""
    chat_files.drop_expired(messages)
    payload: dict[str, Any] = {"model": model, "messages": chat_files.for_api(messages)}
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    timeout = aiohttp.ClientTimeout(total=120, connect=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url or CHAT_URL, headers=headers, json=payload) as response:
            if response.status != 200:
                raise ChatError(f"{response.status} - {await response.text()}")
            result = await response.json()
    answer = result["choices"][0]["message"]["content"].strip()
    if not answer:
        raise ValueError("ChatGPT API returned an empty answer")
    return answer


@dataclass
class Conversation:
    """1 つの会話の履歴と、その会話を 1 つずつ進める鍵.

    返信が重なると、後の返信が前の (まだ断られるかわからない) 発言を含めて送ってしまい、前の発言を外せなくなる
    (#293 のレビュー). 会話ごとに鍵を取り、発言を足してから返事を受けるまで (外すまで) を 1 つずつ行う."""

    messages: list[dict[str, Any]]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Conversations:
    """(チャンネル, メッセージ) → その会話. 古いものから ``limit`` 件を超えた分を忘れる."""

    def __init__(self, limit: int = 1000):
        self.limit = limit
        self._by_message: OrderedDict[tuple[int, int], Conversation] = OrderedDict()

    def find(self, channel_id: int, message_id: int | None) -> Conversation | None:
        if message_id is None:
            return None
        key = (channel_id, message_id)
        conversation = self._by_message.get(key)
        if conversation is not None:
            self._by_message.move_to_end(key)
        return conversation

    def remember(self, channel_id: int, message_id: int, conversation: Conversation) -> None:
        self._by_message[(channel_id, message_id)] = conversation
        self._by_message.move_to_end((channel_id, message_id))
        while len(self._by_message) > self.limit:
            self._by_message.popitem(last=False)
