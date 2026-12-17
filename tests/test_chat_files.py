"""メンションの会話の PDF 添付 (src/chat_files.py): 履歴は file_id だけを持ち、PDF は 1 日で OpenAI 側から消えるので、
期限の来た PDF は送る前に注記に置き換える. 返信は Discord の 2000 字に収まるよう分ける."""
import asyncio
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer

from src import chat_files
from src.chat_files import (DEFAULT_PROMPT, EXPIRES_S, MARGIN_S, drop_expired, for_api, is_pdf, pdf_bytes, split_reply,
                             user_content)


class PdfDetectionTests(unittest.TestCase):
    def test_by_content_type_or_extension(self):
        self.assertTrue(is_pdf("application/pdf", "x.bin"))
        self.assertTrue(is_pdf("application/pdf; charset=binary", "x"))
        self.assertTrue(is_pdf(None, "Report.PDF"), "Discord may leave content_type empty")
        self.assertFalse(is_pdf("audio/mpeg", "a.m4a"))
        self.assertFalse(is_pdf("image/png", "a.png"))


class ContentTests(unittest.TestCase):
    def test_no_pdf_keeps_the_plain_string(self):
        self.assertEqual(user_content("hello", []), "hello")

    def test_pdf_parts_then_the_question(self):
        content = user_content("", [("a.pdf", "file-1", 10)], now=100.0)
        self.assertEqual(content[0], {"type": "file", "file": {"file_id": "file-1"}, "filename": "a.pdf", "uploaded_at": 100.0, "bytes": 10})
        self.assertEqual(content[-1], {"type": "text", "text": DEFAULT_PROMPT}, "a PDF alone asks for a summary")

    def test_the_api_gets_no_local_marks(self):
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": user_content("q", [("a.pdf", "file-1", 10)], now=1.0)}]
        sent = for_api(messages)
        self.assertEqual(sent[1]["content"][0], {"type": "file", "file": {"file_id": "file-1"}})
        self.assertIn("filename", messages[1]["content"][0], "the history keeps its marks")

    def test_expired_pdfs_become_a_note(self):
        old = {"role": "user", "content": user_content("q1", [("old.pdf", "file-old", 10)], now=0.0)}
        new = {"role": "user", "content": user_content("q2", [("new.pdf", "file-new", 20)], now=EXPIRES_S)}
        messages = [{"role": "system", "content": "s"}, old, {"role": "assistant", "content": "a"}, new]
        self.assertEqual(pdf_bytes(messages), 30)
        self.assertEqual(drop_expired(messages, now=EXPIRES_S - MARGIN_S - 1), [], "before the margin nothing goes")
        self.assertEqual(drop_expired(messages, now=EXPIRES_S - MARGIN_S), ["old.pdf"])
        self.assertEqual(old["content"][0], {"type": "text", "text": "（添付PDF「old.pdf」は期限切れで参照できません）"})
        self.assertEqual(old["content"][1], {"type": "text", "text": "q1"})
        self.assertEqual(new["content"][0]["file"], {"file_id": "file-new"})
        self.assertEqual(pdf_bytes(messages), 20, "an expired PDF is no longer sent, so it no longer counts")


class SplitTests(unittest.TestCase):
    def test_short_stays_whole(self):
        self.assertEqual(split_reply("abc"), ["abc"])

    def test_splits_at_a_newline_within_the_limit(self):
        text = "a" * 1500 + "\n" + "b" * 1500
        self.assertEqual(split_reply(text), ["a" * 1500, "b" * 1500])

    def test_a_long_line_is_cut_at_the_limit(self):
        chunks = split_reply("x" * 4500)
        self.assertEqual([len(c) for c in chunks], [2000, 2000, 500])


class UploadTests(unittest.TestCase):
    def test_upload_sends_the_purpose_and_the_one_day_expiry(self):
        seen = {}

        async def files(request):
            form = await request.post()
            seen.update({k: (v if isinstance(v, str) else (v.filename, v.file.read())) for k, v in form.items()})
            seen["auth"] = request.headers["Authorization"]
            return web.json_response({"id": "file-abc"})

        async def run():
            app = web.Application()
            app.router.add_post("/v1/files", files)
            async with TestServer(app) as server:
                with mock.patch.object(chat_files, "FILES_URL", str(server.make_url("/v1/files"))):
                    return await chat_files.upload_pdf("tok", "a.pdf", b"%PDF-1.4")

        self.assertEqual(asyncio.run(run()), "file-abc")
        self.assertEqual(seen["purpose"], "user_data")
        self.assertEqual(seen["expires_after[anchor]"], "created_at")
        self.assertEqual(seen["expires_after[seconds]"], str(EXPIRES_S))
        self.assertEqual(seen["file"], ("a.pdf", b"%PDF-1.4"))
        self.assertEqual(seen["auth"], "Bearer tok")

    def test_a_refusal_raises(self):
        async def files(request):
            return web.Response(status=400, text="bad")

        async def run():
            app = web.Application()
            app.router.add_post("/v1/files", files)
            async with TestServer(app) as server:
                with mock.patch.object(chat_files, "FILES_URL", str(server.make_url("/v1/files"))):
                    await chat_files.upload_pdf("tok", "a.pdf", b"x")

        with self.assertRaises(chat_files.UploadError):
            asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
