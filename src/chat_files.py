"""メンションの会話に添付された PDF を LLM に読ませる (OpenAI の Files API と Chat Completions の file 入力).

PDF は ``purpose=user_data`` でアップロードし、会話の履歴には ``file_id`` だけを持つ: 返信で会話を続けても
PDF 本体を毎回送り直さない. アップロードしたファイルは ``expires_after`` で ``EXPIRES_S`` (1 日) 後に
OpenAI 側で消える: bot が消し忘れても残らず、削除の仕組みも要らない. 期限の来た PDF を指す履歴は、
送る前に ``drop_expired`` が注記に置き換える (消えた file_id を送ると会話ごと断られるため).
"""

from __future__ import annotations

import time
from typing import Any

import aiohttp

FILES_URL = "https://api.openai.com/v1/files"
EXPIRES_S = 86400  # 1 日. API の範囲は 3600 (1 時間) から 2592000 (30 日)
MARGIN_S = 600  # 期限の少し前から履歴では使わない (時計のずれと応答の待ち時間)
_LOCAL_KEYS = ("filename", "uploaded_at", "bytes")  # 履歴の file 部分に bot が付ける印. API には送らない
# 1 つの会話で送る PDF の合計の上限. 会話は毎回すべての PDF を送るので、1 件ずつではなく合計で見る (#293 のレビュー).
# API の合計の上限より小さく取る
MAX_TOTAL_BYTES = 32 * 1024 * 1024
DEFAULT_PROMPT = "このPDFの内容を要約してください。"


class UploadError(Exception):
    pass


def is_pdf(content_type: str | None, filename: str) -> bool:
    """Discord の添付が PDF か. content_type が付かないこともあるので拡張子でも見る."""
    if content_type and content_type.split(";")[0].strip().lower() == "application/pdf":
        return True
    return filename.lower().endswith(".pdf")


async def upload_pdf(token: str, filename: str, data: bytes, *, expires_s: int = EXPIRES_S) -> str:
    """PDF を Files API に上げて file_id を返す. ``expires_s`` 秒後に OpenAI 側で消える."""
    form = aiohttp.FormData()
    form.add_field("purpose", "user_data")
    form.add_field("expires_after[anchor]", "created_at")
    form.add_field("expires_after[seconds]", str(expires_s))
    form.add_field("file", data, filename=filename, content_type="application/pdf")
    timeout = aiohttp.ClientTimeout(total=120, connect=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(FILES_URL, headers={"Authorization": f"Bearer {token}"}, data=form) as response:
            if response.status != 200:
                raise UploadError(f"{response.status}: {(await response.text())[:300]}")
            return (await response.json())["id"]


def user_content(prompt: str, files: list[tuple[str, str, int]], now: float | None = None) -> str | list[dict[str, Any]]:
    """ユーザーの発言の content. PDF (``(ファイル名, file_id, バイト数)``) がなければ今までどおり文字列."""
    if not files:
        return prompt
    at = time.time() if now is None else now
    parts: list[dict[str, Any]] = [
        {"type": "file", "file": {"file_id": file_id}, "filename": name, "uploaded_at": at, "bytes": size}
        for name, file_id, size in files
    ]
    parts.append({"type": "text", "text": prompt or DEFAULT_PROMPT})
    return parts


def pdf_bytes(messages: list[dict[str, Any]]) -> int:
    """履歴に残っている (次に送られる) PDF の合計バイト数."""
    return sum(
        part.get("bytes", 0)
        for m in messages if isinstance(m.get("content"), list)
        for part in m["content"] if part.get("type") == "file"
    )


def drop_expired(messages: list[dict[str, Any]], now: float | None = None) -> list[str]:
    """履歴のうち期限の来た PDF をその場で注記に置き換え、置き換えたファイル名を返す."""
    limit = (time.time() if now is None else now) - (EXPIRES_S - MARGIN_S)
    dropped: list[str] = []
    for m in messages:
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for i, part in enumerate(content):
            if part.get("type") == "file" and part.get("uploaded_at", 0) <= limit:
                name = part.get("filename", "PDF")
                dropped.append(name)
                content[i] = {"type": "text", "text": f"（添付PDF「{name}」は期限切れで参照できません）"}
    return dropped


def for_api(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """API に送る形: 履歴の file 部分に bot が付けた印 (``_LOCAL_KEYS``) を外す."""
    out = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            content = [{k: v for k, v in p.items() if k not in _LOCAL_KEYS} for p in content]
            m = {**m, "content": content}
        out.append(m)
    return out


def split_reply(text: str, limit: int = 2000) -> list[str]:
    """Discord の 1 メッセージの上限 (2000 字) に収まるよう分ける. なるべく改行で切る."""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks
