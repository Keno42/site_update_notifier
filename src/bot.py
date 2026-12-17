from typing import Any
import discord
import asyncio
import aiohttp
import re
import os
import logging
import random
from datetime import datetime
from config.config import CACHE_FILE
from config import config
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
import requests
import tempfile
from . import chat, chat_files, lesson, transcribe

TOKEN = config.TOKEN
CHANNEL_ID = getattr(config, "CHANNEL_ID", 0)
CHECK_URL = getattr(config, "CHECK_URL", "")
CHECK_INTERVAL = getattr(config, "CHECK_INTERVAL", 86400)
ERROR_INTERVAL = getattr(config, "ERROR_INTERVAL", 86400)
HEALTH_CHECK_GREETING = getattr(config, "HEALTH_CHECK_GREETING", "")
GREETINGS = getattr(config, "GREETINGS", [])
CHATGPT_TOKEN = config.CHATGPT_TOKEN
SYSTEM_PROMPT = config.SYSTEM_PROMPT
GPT_MODEL = config.GPT_MODEL
REASONING_EFFORT = config.REASONING_EFFORT
ERROR_MESSAGE = getattr(config, "ERROR_MESSAGE", "")
SITE_UPDATE_MESSAGE = getattr(config, "SITE_UPDATE_MESSAGE", "{titles_text}")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
)

# Discord setup
intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)
sync_lesson_commands = lesson.setup(client, config, explain=lambda messages: call_chatgpt_with_history(messages))  # フィードバック後の解説 (/lesson-configure)

# Slack setup
bot_token = getattr(config, "XOXB_TOKEN", "")
app_token = getattr(config, "XAPP_TOKEN", "")

previous_content = None
if CACHE_FILE:
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                previous_content = f.read()
            logging.info("キャッシュファイルから前回の内容を読み込みました。")
        except Exception as e:
            logging.error(f"キャッシュファイルの読み込みに失敗しました: {e}")


def extract_titles(html: str):
    pattern = r'<h3 class="[a-z\-_]*title">\s*<a href="([^"]+)">([^<]+)</a>\s*</h3>'
    return re.findall(pattern, html)


def update_cache(new_content: str):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            f.write(new_content)
        logging.info("キャッシュファイルを更新しました。")
    except Exception as e:
        logging.error(f"キャッシュファイルの更新に失敗しました: {e}")


async def fetch_site_content(session, url: str):
    try:
        async with session.get(url) as response:
            response.raise_for_status()
            return await response.text()
    except aiohttp.ClientError as e:
        logging.error(f"サイト取得エラー: {e}")
        raise


async def call_chatgpt_with_history(messages):
    """/lesson の解説が使う. 断られたら決まりの文を返す."""
    try:
        return await chat.complete(messages, token=CHATGPT_TOKEN, model=GPT_MODEL, reasoning_effort=REASONING_EFFORT)
    except chat.ChatError as e:
        logging.error(f"ChatGPT API request failed: {e}")
        return ERROR_MESSAGE or "今は返信できませんでした。少し待って、もう一度送ってください。"


website_task = None


@client.event
async def on_ready():
    global sync_lesson_commands, website_task
    logging.info(f"Logged in as {client.user}")
    if sync_lesson_commands is not None:
        try:
            await sync_lesson_commands()
        except Exception:
            logging.exception("スラッシュコマンドの同期に失敗しました。再接続時に再試行します。")
        else:
            sync_lesson_commands = None
    if CHECK_URL and CACHE_FILE and CHANNEL_ID:
        if website_task is None or website_task.done():
            website_task = asyncio.create_task(check_website())
    else:
        logging.info(
            "CHECK_URLまたはCACHE_FILEまたはCHANNEL_IDが設定されていないため、サイトチェックをスキップします。"
        )


conversations = chat.Conversations()


@client.event
async def on_message(message):
    if message.author == client.user:
        return

    # BotへのメンションまたはBotのロールが呼ばれた場合に反応
    bot_mentioned = client.user in message.mentions
    role_mentioned = False
    if message.guild:
        bot_member = message.guild.get_member(client.user.id)
        if bot_member:
            bot_roles = {role.id for role in bot_member.roles}
            role_mentions = {role.id for role in message.role_mentions}
            role_mentioned = bool(bot_roles & role_mentions)
    if bot_mentioned or role_mentioned:
        prompt = (
            message.content.replace(f"<@{client.user.id}>", "")
            .replace(f"<@!{client.user.id}>", "")
            .strip()
        )

        # Check for attached audio in the Discord message (similar to Slack logic)
        audio_files = []
        pdf_files = []
        for attachment in message.attachments:
            if attachment.content_type and attachment.content_type.startswith("audio/"):
                audio_files.append(attachment)
            elif chat_files.is_pdf(attachment.content_type, attachment.filename):
                pdf_files.append(attachment)

        if not prompt and not audio_files and not pdf_files:
            await message.reply("何か質問してにゃ。")
            return
        channel_id = message.channel.id
        reference_id = message.reference.message_id if message.reference else None
        # 会話の続きは、その会話のメッセージへの (同じチャンネルでの) 返信だけ (src/chat.py)
        conversation = conversations.find(channel_id, reference_id)
        if conversation is None:
            conversation = chat.Conversation([{"role": "system", "content": SYSTEM_PROMPT}])
        async with conversation.lock:  # 同じ会話への返信は 1 つずつ (chat.Conversation)
            await converse(message, conversation, prompt, audio_files, pdf_files)
        return
    if GREETINGS and HEALTH_CHECK_GREETING in message.content.lower():
        await message.channel.send(random.choice(GREETINGS))


async def converse(message, conversation: chat.Conversation, prompt: str, audio_files, pdf_files) -> None:
    """会話に 1 つ発言を足して返事をする. 会話の鍵を取ってから呼ぶ."""
    channel_id = message.channel.id
    history = conversation.messages
    if message.reference and message.author.bot and (len(history) - 1) // 2 >= 3:
        return
    uploaded: list[tuple[str, str, int]] = []
    if pdf_files and not audio_files:  # 音声があれば今までどおり書き起こしだけ
        # 期限の来た PDF はもう送られないので、上限の計算に入れない
        chat_files.drop_expired(history)
        async with message.channel.typing():
            result = await upload_pdfs(message, pdf_files, chat_files.pdf_bytes(history))
        if result is None:
            return
        uploaded = result
    turn = {"role": "user", "content": chat_files.user_content(prompt, uploaded)}
    history.append(turn)
    conversations.remember(channel_id, message.id, conversation)
    try:
        async with message.channel.typing():
            if audio_files:
                texts = []
                for attachment in audio_files:
                    try:
                        texts.append(await transcribe_attachment(attachment, prompt))
                    except Exception as e:
                        logging.exception("音声ファイルの処理に失敗しました")
                        await message.reply(f"音声ファイルの処理に失敗しました: {e}")
                reply_text = (
                    "書き起こしが完了しました:\n" + "\n".join(texts) if texts else ""
                )
            else:
                reply_text = await chat.complete(
                    history, token=CHATGPT_TOKEN, model=GPT_MODEL, reasoning_effort=REASONING_EFFORT
                )
        if not reply_text:
            return
        chunks = chat_files.split_reply(reply_text)
        sent = [await message.reply(chunks[0])]
        for chunk in chunks[1:]:
            sent.append(await message.channel.send(chunk))
        history.append({"role": "assistant", "content": reply_text})
        for reply in sent:
            conversations.remember(channel_id, reply.id, conversation)
    except Exception:
        logging.exception("チャットへの返信に失敗しました")
        # 断られた発言 (読めなかった PDF を含む) を会話に残さない: 残すと続きの返信がすべて同じ理由で断られる
        history[:] = [m for m in history if m is not turn]
        try:
            await message.reply(
                ERROR_MESSAGE or "返信に失敗しました。少し待って、もう一度送ってください。"
            )
        except Exception:
            logging.exception("失敗の通知も送れませんでした")


async def upload_pdfs(message, pdf_files, in_history: int) -> list[tuple[str, str, int]] | None:
    """添付 PDF を Files API に上げて ``(ファイル名, file_id, バイト数)`` を返す. 上げられなければ理由を返信して None.

    会話は毎回すべての PDF を送るので、会話に残っている PDF (``in_history`` バイト) と合わせて上限を見る."""
    total = in_history + sum(attachment.size for attachment in pdf_files)
    if total > chat_files.MAX_TOTAL_BYTES:
        limit_mb = chat_files.MAX_TOTAL_BYTES // (1024 * 1024)
        await message.reply(f"PDF が大きすぎて読めません（1 つの会話で合わせて {limit_mb}MB まで）。新しいメンションで送ってください。")
        return None
    uploaded = []
    for attachment in pdf_files:
        try:
            data = await attachment.read()
            file_id = await chat_files.upload_pdf(CHATGPT_TOKEN, attachment.filename, data)
        except Exception:
            logging.exception("PDF のアップロードに失敗しました")
            await message.reply(f"PDF「{attachment.filename}」を読み込めませんでした。少し待って、もう一度送ってください。")
            return None
        logging.info(f"PDF をアップロードしました: {attachment.filename} -> {file_id}")
        uploaded.append((attachment.filename, file_id, attachment.size))
    return uploaded


async def transcribe_attachment(attachment: discord.Attachment, context: str) -> str:
    """Discord の音声添付を一時ファイルに保存して書き起こす."""
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "audio.m4a")
        await attachment.save(path)
        return await asyncio.to_thread(transcribe.transcribe_file, path, context)


async def check_website():
    global previous_content
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                content = await fetch_site_content(session, CHECK_URL)
                if previous_content is None:
                    previous_content = content
                    update_cache(content)
                    logging.info("初回チェック完了。キャッシュファイルに保存しました。")
                else:
                    old_list = extract_titles(previous_content)
                    new_list = extract_titles(content)
                    added_entries = [item for item in new_list if item not in old_list]
                    if added_entries:
                        channel = client.get_channel(CHANNEL_ID)
                        if channel:
                            formatted_list = []
                            for url, title in added_entries:
                                formatted_list.append(f"タイトル: {title}\nURL: {url}")
                            titles_text = "\n\n".join(formatted_list)
                            message_to_send = SITE_UPDATE_MESSAGE.format(
                                titles_text=titles_text
                            )
                            await channel.send(message_to_send)
                            logging.info(
                                "更新を検知し、以下の内容で通知を送信しました:"
                            )
                            logging.info(titles_text)
                        else:
                            logging.error("指定したチャンネルが見つかりません。")
                        previous_content = content
                        update_cache(content)
                    else:
                        current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        logging.info(
                            f"更新は検知されませんでした。 現在の時刻: {current_time}"
                        )
                await asyncio.sleep(CHECK_INTERVAL)
            except Exception as e:
                logging.error(f"エラーが発生しました: {e}")
                await asyncio.sleep(ERROR_INTERVAL)


if bot_token:
    slack_app = App(token=bot_token)
    logging.info("Slack 初期化")

    @slack_app.event("message")
    def handle_message_events(body: dict[str, Any], logger: logging.Logger) -> None:
        logging.info("メッセージ受信")
        event = body.get("event", {})
        message_text = event.get("text", "")
        channel_id = event.get("channel", "")
        ts = event.get("ts", "")
        files = event.get("files", [])
        for file_info in files:
            if file_info.get("mimetype", "").startswith("audio/"):
                audio_url = file_info.get("url_private_download")
                headers = {"Authorization": f"Bearer {bot_token}"}
                try:
                    logger.info(f"音声ファイルのダウンロードを開始: {audio_url}")
                    response = requests.get(
                        audio_url, headers=headers, timeout=60, stream=True
                    )
                    response.raise_for_status()
                    with tempfile.TemporaryDirectory() as td:
                        path = os.path.join(td, "audio.m4a")
                        with open(path, "wb") as f:
                            for chunk in response.iter_content(chunk_size=8192):
                                f.write(chunk)
                        final_result = transcribe.transcribe_file(path, message_text)
                    logger.info(f"Final transcription:\n{final_result}")
                    # Post a Slack reply in the thread where the audio was posted
                    slack_app.client.chat_postMessage(
                        channel=channel_id,
                        text=f"書き起こしが完了しました:\n{final_result}",
                        thread_ts=ts,
                    )
                except Exception as e:
                    logger.error(f"Failed to process audio file: {e}")
            else:
                logger.info("No audio files attached in the Slack message.")
                slack_app.client.chat_postMessage(
                    channel=channel_id,
                    text="添付されている音声ファイルが見つかりませんでした。",
                    thread_ts=ts,
                )

        if not files:
            logger.info("No files attached in the Slack message.")


async def start_slack():
    handler = SocketModeHandler(slack_app, app_token)
    logging.info("Slack ログイン")
    await asyncio.to_thread(handler.start)


async def main():
    discord_task = asyncio.create_task(client.start(config.TOKEN))
    if bot_token:
        slack_task = asyncio.create_task(start_slack())
        await asyncio.gather(discord_task, slack_task)
    else:
        await discord_task


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
