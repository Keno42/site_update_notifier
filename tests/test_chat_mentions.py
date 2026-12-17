"""メンションの会話を本物の ``on_message`` に通し、OpenAI への送信を偽のサーバで受けて確かめる (#293 のレビュー).

- 会話は返信でつながったものだけ: 別のチャンネルや無関係なメッセージへの返信に、ほかの会話の PDF は送られない
- 期限 (1 日) の来た PDF の file_id は送られない
- PDF は 1 つの会話で合わせて ``MAX_TOTAL_BYTES`` まで (期限の来た PDF は数えない). 断られた発言 (読めなかった PDF) は
  会話に残らない. 同じ会話への返信が重なっても 1 つずつ進む
"""
import asyncio
import itertools
import json
import sys
import time
import types
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer

MB = 1024 * 1024
BOT_ID = 4242


def _import_bot():
    """src.bot は config/config.py (秘密を含み、リポジトリにない) を読むので、テストの値で読み込む."""
    stub = types.ModuleType("config.config")
    stub.__dict__.update(TOKEN="t", CHATGPT_TOKEN="tok", SYSTEM_PROMPT="sys", GPT_MODEL="m", REASONING_EFFORT="", CACHE_FILE="")
    had = "config.config" in sys.modules
    sys.modules.setdefault("config.config", stub)
    try:
        from src import bot
    finally:
        if not had:
            sys.modules.pop("config.config", None)
    return bot


bot = _import_bot()
from src import chat, chat_files  # noqa: E402

_ids = itertools.count(1000)


class Sent:
    def __init__(self):
        self.id = next(_ids)


class Typing:
    async def __aenter__(self):
        pass

    async def __aexit__(self, *exc):
        pass


class Channel:
    def __init__(self, channel_id):
        self.id = channel_id
        self.sent = []

    def typing(self):
        return Typing()

    async def send(self, text):
        self.sent.append(text)
        return Sent()


class Attachment:
    def __init__(self, filename, size):
        self.filename = filename
        self.content_type = "application/pdf"
        self.size = size

    async def read(self):
        return b"%PDF-1.4 " + self.filename.encode()


class Message:
    def __init__(self, channel, text, attachments=(), reply_to=None):
        self.id = next(_ids)
        self.channel = channel
        self.content = f"<@{BOT_ID}> {text}"
        self.attachments = list(attachments)
        self.reference = types.SimpleNamespace(message_id=reply_to) if reply_to is not None else None
        self.author = types.SimpleNamespace(bot=False)
        self.guild = None
        self.mentions = [bot.client.user]
        self.role_mentions = []
        self.replies = []
        self.reply_ids = []

    async def reply(self, text):
        self.replies.append(text)
        sent = Sent()
        self.reply_ids.append(sent.id)
        return sent


class FakeOpenAI:
    """/v1/files と /v1/chat/completions. ``refuse_files`` の file_id を含む会話は 400 で断る."""

    def __init__(self):
        self.chats = []
        self.uploads = 0
        self.refuse_files = set()

    async def files(self, request):
        await request.post()
        self.uploads += 1
        return web.json_response({"id": f"file-{self.uploads}"})

    async def completions(self, request):
        body = await request.json()
        self.chats.append(body)
        if any(f in json.dumps(body) for f in self.refuse_files):
            await asyncio.sleep(0.2)  # 断るまでの間に、同じ会話への次の返信が来る
            return web.Response(status=400, text="file too large")
        return web.json_response({"choices": [{"message": {"content": f"answer {len(self.chats)}"}}]})

    def file_ids(self, n=-1):
        return sorted(set(part["file"]["file_id"] for m in self.chats[n]["messages"] if isinstance(m["content"], list)
                          for part in m["content"] if part["type"] == "file"))


class MentionTests(unittest.TestCase):
    def run_messages(self, steps):
        """``steps(send)`` を偽の OpenAI と新しい会話の記録で動かす. ``send(message)`` は on_message に渡す."""
        api = FakeOpenAI()

        async def main():
            app = web.Application()
            app.router.add_post("/v1/files", api.files)
            app.router.add_post("/v1/chat/completions", api.completions)
            async with TestServer(app) as server:
                with mock.patch.object(type(bot.client), "user", new_callable=mock.PropertyMock,
                                       return_value=types.SimpleNamespace(id=BOT_ID)), \
                        mock.patch.object(bot, "conversations", chat.Conversations()), \
                        mock.patch.object(chat, "CHAT_URL", str(server.make_url("/v1/chat/completions"))), \
                        mock.patch.object(chat_files, "FILES_URL", str(server.make_url("/v1/files"))):
                    await steps(bot.on_message)

        asyncio.run(main())
        return api

    def test_another_channel_or_an_unrelated_reply_gets_no_one_else_s_pdf(self):
        a, b = Channel(1), Channel(2)

        async def steps(send):
            await send(Message(a, "", [Attachment("private.pdf", MB)]))
            await send(Message(b, "hello", reply_to=999))  # 別のチャンネルの無関係なメッセージへの返信
            await send(Message(a, "hi", reply_to=998))  # 同じチャンネルでも、会話の外への返信
            await send(Message(b, "new"))

        api = self.run_messages(steps)
        self.assertEqual(api.file_ids(0), ["file-1"])
        for n in (1, 2, 3):
            self.assertEqual(api.file_ids(n), [], f"request {n} must not carry the other conversation's PDF")
            self.assertEqual(len(api.chats[n]["messages"]), 2, "a fresh conversation: system + the one question")

    def test_a_reply_to_the_conversation_continues_it_with_its_pdf(self):
        a = Channel(1)

        async def steps(send):
            first = Message(a, "", [Attachment("doc.pdf", MB)])
            await send(first)
            await send(Message(a, "page 2?", reply_to=first.reply_ids[0]))  # bot の返事への返信
            await send(Message(a, "and?", reply_to=first.id))  # 自分の最初の発言への返信

        api = self.run_messages(steps)
        self.assertEqual(api.uploads, 1)
        self.assertEqual(api.file_ids(1), ["file-1"])
        self.assertEqual([m["role"] for m in api.chats[1]["messages"]], ["system", "user", "assistant", "user"])
        self.assertEqual(api.file_ids(2), ["file-1"])

    def test_an_expired_pdf_is_never_sent(self):
        a = Channel(1)
        later = time.time() + chat_files.EXPIRES_S

        async def steps(send):
            first = Message(a, "", [Attachment("doc.pdf", MB)])
            await send(first)
            with mock.patch.object(chat_files.time, "time", return_value=later):
                await send(Message(a, "again", reply_to=first.reply_ids[0]))

        api = self.run_messages(steps)
        self.assertEqual(api.file_ids(0), ["file-1"])
        self.assertEqual(api.file_ids(1), [], "the expired file_id must not reach the request")
        self.assertNotIn("file-1", json.dumps(api.chats[1]))
        self.assertIn("期限切れ", json.dumps(api.chats[1], ensure_ascii=False))

    def test_the_pdfs_of_a_conversation_are_limited_together(self):
        a = Channel(1)
        replies = {}

        async def steps(send):
            two = Message(a, "", [Attachment("a.pdf", 20 * MB), Attachment("b.pdf", 20 * MB)])
            await send(two)
            replies["two"] = two.replies
            first = Message(a, "", [Attachment("a.pdf", 20 * MB)])
            await send(first)
            more = Message(a, "", [Attachment("b.pdf", 20 * MB)], reply_to=first.reply_ids[0])
            await send(more)
            replies["more"] = more.replies

        api = self.run_messages(steps)
        self.assertIn("合わせて 32MB まで", replies["two"][0])
        self.assertIn("合わせて 32MB まで", replies["more"][0])
        self.assertEqual(api.uploads, 1, "a refused PDF is not uploaded")
        self.assertEqual(len(api.chats), 1)

    def test_an_expired_pdf_no_longer_counts_toward_the_limit(self):
        a = Channel(1)
        replies = {}
        later = time.time() + chat_files.EXPIRES_S

        async def steps(send):
            first = Message(a, "", [Attachment("big.pdf", 30 * MB)])
            await send(first)
            with mock.patch.object(chat_files.time, "time", return_value=later):
                small = Message(a, "", [Attachment("small.pdf", 5 * MB)], reply_to=first.reply_ids[0])
                await send(small)
            replies["small"] = small.replies

        api = self.run_messages(steps)
        self.assertEqual(replies["small"], ["answer 2"])
        self.assertEqual(api.uploads, 2)
        self.assertEqual(api.file_ids(1), ["file-2"], "only the new PDF is sent")

    def test_overlapping_replies_go_one_at_a_time(self):
        a = Channel(1)
        replies = {}
        api = FakeOpenAI()
        api.refuse_files.add("file-1")

        async def steps(send):
            first = Message(a, "hi")
            await send(first)
            bad = Message(a, "", [Attachment("bad.pdf", MB)], reply_to=first.reply_ids[0])
            good = Message(a, "meanwhile", reply_to=first.reply_ids[0])
            await asyncio.gather(send(bad), send(good))
            replies.update(bad=bad.replies, good=good.replies)
            await send(Message(a, "after", reply_to=good.reply_ids[0]))

        with mock.patch.object(sys.modules[__name__], "FakeOpenAI", lambda: api):
            self.run_messages(steps)
        self.assertEqual(replies["bad"], ["返信に失敗しました。少し待って、もう一度送ってください。"])
        self.assertEqual(replies["good"], ["answer 3"], "the overlapping reply waits and is not refused with the bad PDF")
        for n in (2, 3):
            self.assertEqual(api.file_ids(n), [], f"request {n} must not carry the refused PDF")
        self.assertEqual([m["role"] for m in api.chats[3]["messages"]], ["system", "user", "assistant", "user", "assistant", "user"])

    def test_a_refused_turn_leaves_the_conversation(self):
        a = Channel(1)
        replies = {}

        async def steps(send):
            first = Message(a, "hi")
            await send(first)
            api.refuse_files.add("file-1")
            bad = Message(a, "", [Attachment("bad.pdf", MB)], reply_to=first.reply_ids[0])
            await send(bad)
            replies["bad"] = bad.replies
            await send(Message(a, "still there?", reply_to=first.reply_ids[0]))

        api = FakeOpenAI()
        with mock.patch.object(sys.modules[__name__], "FakeOpenAI", lambda: api):
            self.run_messages(steps)
        self.assertEqual(len(api.chats), 3)
        self.assertEqual(replies["bad"], ["返信に失敗しました。少し待って、もう一度送ってください。"])
        self.assertEqual(api.file_ids(2), [], "the refused PDF is not sent again")
        self.assertEqual([m["role"] for m in api.chats[2]["messages"]], ["system", "user", "assistant", "user"])


if __name__ == "__main__":
    unittest.main()
