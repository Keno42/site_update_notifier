"""/lesson: 前回レッスンの振り返り (src/review.py) → report → 次のレッスン生成 → 投稿.
/lesson-auto: 振り返りも自己申告もせず生成 → 投稿 (auto モード: できた前提でペースが上がる).

language-learning-audio (submodule: external/language-learning-audio) の CLI を
subprocess で呼ぶ. 永続化するのはユーザーごとの learner.json、振り返りのキュー
pending_review.json (src/review_queue.py)、カードの予定 scene_queue.json /
reading_queue.json (src/cards.py)、フィードバック用のレッスンの記録 (src/feedback.py) で、
作業ディレクトリの生成物は投稿後に消す. カードのデッキは毎回 CLI から読み、保存しない.

旅程のプロフィール (language-learning-audio #132) があれば、生成に --trip で渡す (旅行の
can-do 項目を先に教える順番になる. ペースは変わらない). ユーザーのディレクトリの trip.toml、
なければチャンネルのトピックの [trip] (src/trip.py). レッスンの記録に残すのはその sha256 だけ.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

import discord
from discord import app_commands

from . import (
    feedback,
    levers,
    listening,
    newlist,
    reading,
    scenes,
    speech,
    trip,
    usersettings,
    version,
    weekly,
)
from .cards import CardQueue
from .interaction import answers_on_failure
from .review import VIEW_TIMEOUT, ReviewSession, ReviewView, backlog_detail, log_review, read_review_log, review_note
from .review_queue import REFINE_VERSION, ReviewQueue
from . import feedback_sync, own, secrets_box

LLA_DIR = (
    Path(__file__).resolve().parent.parent / "external" / "language-learning-audio"
)
FEEDBACK_GUIDE = "聞き終えたら「フィードバック」ボタン（または /lesson-feedback）で手応えを記録してください（30秒ほど）。"



@dataclass
class LessonConfig:
    root: Path
    users: dict[int, str]
    channel_id: int = 0
    guild_id: int = 0
    curriculum: str = "curricula/is-en"
    known: str = "ja"
    profile: str = "profiles/edge-is-ja.toml"
    minutes: float = 30
    extra_args: list[str] = field(default_factory=list)
    keep_cache: bool = False
    upload_limit_mb: float = 20
    review_limit: int = 20  # 1 回の振り返りの最大問数. 0 なら期限の来ている問いすべて
    timeout_min: float = 60
    # 振り返りの後半に出す場面カード・読みカードの枚数. 問いをその分減らすので振り返りの
    # 時間は増えない. 0 なら出さない
    scene_cards: int = 3
    reading_cards: int = 3
    # 場面ごとの準備状況をレッスンの投稿に添える間隔 (日). 0 なら添えない
    readiness_days: int = 7
    # 旅程の設定 (trip.toml / チャンネルのトピック) の地名 (places) も読みカードにする.
    # カードは振り返りのチャンネルに出るので、trip.toml の地名を他の人に見せたくないなら False に
    reading_own_places: bool = True
    # 新しいユーザーの既定 (/lesson-configure で変えられる). 設定ができる前からのユーザーは今までどおり
    # (minutes の長さ・フィードバックの後に一覧・混ぜる並び, usersettings.load)
    default_minutes: float = 5
    default_new_list: str = "before"
    default_order: str = "new-first"
    python: str = sys.executable
    lla_dir: Path = LLA_DIR
    # language-learning-audio #563: the instructions in Icelandic in OpenAI's realtime voice (the profile's ``command`` speaker); the key is
    # the bot's own OpenAI key (CHATGPT_TOKEN), passed to the generation only. Without it the instructions keep the male native voice
    openai_key: str = field(default="", repr=False)

    def speech_env(self) -> dict[str, str]:
        """The env a lesson's generation gets on top of the bot's: the sealed speech secrets (#119) and the OpenAI key."""
        env = dict(secrets_box.environment())
        if self.openai_key:
            env["OPENAI_API_KEY"] = self.openai_key
        return env

    @classmethod
    def from_module(cls, config: Any) -> "LessonConfig | None":
        """config.py の LESSON_* から作る。LESSON_ROOT と LESSON_USERS がなければ無効."""
        root = getattr(config, "LESSON_ROOT", "")
        users = getattr(config, "LESSON_USERS", {})
        if not root or not users:
            return None
        defaults = cls(root=Path(root), users=dict(users))
        return cls(
            root=Path(root),
            users={int(k): str(v) for k, v in users.items()},
            channel_id=getattr(config, "LESSON_CHANNEL_ID", defaults.channel_id),
            guild_id=getattr(config, "LESSON_GUILD_ID", defaults.guild_id),
            curriculum=getattr(config, "LESSON_CURRICULUM", defaults.curriculum),
            known=getattr(config, "LESSON_KNOWN", defaults.known),
            profile=getattr(config, "LESSON_PROFILE", defaults.profile),
            minutes=getattr(config, "LESSON_MINUTES", defaults.minutes),
            openai_key=getattr(config, "CHATGPT_TOKEN", "") or "",
            extra_args=list(getattr(config, "LESSON_EXTRA_ARGS", [])),
            keep_cache=getattr(config, "LESSON_KEEP_CACHE", defaults.keep_cache),
            upload_limit_mb=getattr(
                config, "LESSON_UPLOAD_LIMIT_MB", defaults.upload_limit_mb
            ),
            review_limit=getattr(config, "LESSON_REVIEW_LIMIT", defaults.review_limit),
            timeout_min=getattr(config, "LESSON_TIMEOUT_MIN", defaults.timeout_min),
            scene_cards=getattr(config, "LESSON_SCENE_CARDS", defaults.scene_cards),
            reading_cards=getattr(
                config, "LESSON_READING_CARDS", defaults.reading_cards
            ),
            readiness_days=getattr(
                config, "LESSON_READINESS_DAYS", defaults.readiness_days
            ),
            reading_own_places=getattr(
                config, "LESSON_READING_OWN_PLACES", defaults.reading_own_places
            ),
            default_minutes=getattr(
                config, "LESSON_DEFAULT_MINUTES", defaults.default_minutes
            ),
            default_new_list=getattr(
                config, "LESSON_DEFAULT_NEW_LIST", defaults.default_new_list
            ),
            default_order=getattr(
                config, "LESSON_DEFAULT_ORDER", defaults.default_order
            ),
        )

    def user_dir(self, name: str) -> Path:
        if not name or "/" in name or name in (".", ".."):
            raise ValueError(f"learner name must be a plain name: {name!r}")
        return self.root / name

    def learner_path(self, name: str) -> Path:
        return self.user_dir(name) / "learner.json"

    def pending_path(self, name: str) -> Path:
        return self.user_dir(name) / "pending_review.json"

    def generating_path(self, name: str) -> Path:
        """今日の振り返りが済み、生成を始めたが、まだ投稿できていない印 (#110): 生成が失敗したら、この印があるので /lesson は振り返りを飛ばして生成だけやり直す."""
        return self.user_dir(name) / "generating.json"

    def reading_path(self, name: str) -> Path:
        return self.user_dir(name) / "reading_queue.json"

    def scene_path(self, name: str) -> Path:
        return self.user_dir(name) / "scene_queue.json"

    def listen_path(self, name: str) -> Path:
        """聞き取りカードの最初のタップの記録 (language-learning-audio #672)."""
        return self.user_dir(name) / listening.LISTEN_LOG

    def readiness_path(self, name: str) -> Path:
        return self.user_dir(name) / "readiness_reminder.json"

    def trip_path(self, name: str) -> Path:
        """その人だけの旅程のプロフィール (手で置く. bot は中身を読まず、CLI に渡すだけ).
        あればチャンネルのトピックの設定より優先する."""
        return self.user_dir(name) / "trip.toml"

    @property
    def question_limit(self) -> int:
        """カードを出すときの問いの上限の目安 (review_limit からカードの分を引く)."""
        cards = max(self.scene_cards, 0) + max(self.reading_cards, 0)
        if self.review_limit <= 0 or cards <= 0:
            return self.review_limit
        return max(self.review_limit - cards, 1)

    def reading_tts_dir(self) -> Path:
        """公開デッキのカードの 🔊 音声のキャッシュ (自分の地名のカードは保存しない)."""
        return self.root / "reading-tts"

    def work_dir(self, name: str) -> Path:
        return self.user_dir(name) / "work"

    def cache_dir(self, name: str) -> Path:
        """keep_cache なら全員で共有する TTS キャッシュ、そうでなければ今回だけの作業用.

        キャッシュのファイル名は音声エンジン・声・速さ・言語・文のハッシュなので、
        学習者をまたいで共有しても混ざらない。"""
        if self.keep_cache:
            return self.root / "tts-cache"
        return self.work_dir(name) / "cache"

    def default_settings(self) -> usersettings.UserSettings:
        return usersettings.UserSettings(
            self.default_minutes, self.default_new_list, self.default_order
        )

    def legacy_settings(self) -> usersettings.UserSettings:
        """設定ができる前からのユーザー: 今までの動作."""
        return usersettings.UserSettings(self.minutes, "after", "spread")

    def user_settings(self, name: str) -> usersettings.UserSettings:
        return usersettings.load(
            self.user_dir(name), self.default_settings(), self.legacy_settings()
        )

    def review_size(self, minutes: float) -> usersettings.ReviewSize:
        """その長さのレッスンの振り返りの量 (BASE_MINUTES で config の値そのまま)."""
        return usersettings.ReviewSize.for_minutes(
            minutes, self.review_limit, self.scene_cards, self.reading_cards
        )

    def known_for(self, name: str) -> str:
        """language-learning-audio #643: その人のレッスンの案内の言語 (/lesson-configure の「案内の言語」、未設定なら LESSON_KNOWN)."""
        return self.user_settings(name).known or self.known

    def profile_for(self, known: str) -> str:
        """その案内の言語の音声プロファイル: LESSON_PROFILE の言語の部分 (「-ja.toml」) を替えたもの. その名前のファイルがなければ
        LESSON_PROFILE のまま (案内の声が合わなくても、レッスンは作れる)."""
        suffix = f"-{self.known}.toml"
        if known == self.known or not self.profile.endswith(suffix):
            return self.profile
        other = self.profile[: -len(suffix)] + f"-{known}.toml"
        if (self.lla_dir / other).exists():
            return other
        logging.warning(f"案内の言語 {known} の音声プロファイル {other} がないので {self.profile} を使います")
        return self.profile

    def generate_args(
        self,
        name: str,
        auto: bool = False,
        trip: Path | None = None,
        lever_args: list[str] | None = None,
        minutes: float | None = None,
        order: str | None = None,
        instructions: str | None = None,
        own_args: list[str] | None = None,
        background: str | None = None,
        known: str | None = None,
    ) -> list[str]:
        """known: audiolesson の --known (``known_for``). None なら LESSON_KNOWN. 音声プロファイルはその言語のもの (``profile_for``).
        instructions: audiolesson の --instructions (UserSettings.instructions_arg). None なら渡さない.
        background: audiolesson の --background (UserSettings.background_arg). None なら渡さない.
        trip: 旅程のプロフィール (Lessons.generate_and_post が trip.resolve で決める).
        lever_args: チャンネルのトピックのレバー (src/levers.py). None なら extra_args のまま.
        minutes: レッスンの長さ (None なら config の LESSON_MINUTES). order: 並び順 (usersettings.ORDER).
        今まで (spread) は渡さない: 並び順を知らない language-learning-audio でも動く."""
        extra = levers.apply(self.extra_args, lever_args)
        if auto and "--auto" not in extra:
            extra.append("--auto")
        if trip is not None and "--trip" not in extra:
            extra += ["--trip", str(trip)]
        return [
            "generate",
            "--curriculum",
            self.curriculum,
            "--known",
            known or self.known,
            "--profile",
            self.profile_for(known or self.known),
            "--minutes",
            f"{(minutes if minutes is not None else self.minutes):g}",
            "--learner",
            str(self.learner_path(name)),
            "--out",
            str(self.work_dir(name)),
            "--cache",
            str(self.cache_dir(name)),
            *extra,
            *(["--order", order] if order and order != "spread" else []),
            *(["--instructions", instructions] if instructions else []),
            *(own_args or []),  # language-learning-audio #428: the learner's own name and age (src/own.py), only when set
            *(["--background", background] if background else []),  # language-learning-audio #625: the asides' background
        ]

    def report_args(
        self,
        name: str,
        failed: list[str],
        lesson: int | None = None,
        hesitated: list[str] | None = None,
        recalled: list[str] | None = None,
        sooner: list[str] | None = None,
        load: str | None = None,
        gaps: dict[str, int] | None = None,
        sooner_reasons: list[str] | None = None,
    ) -> list[str]:
        """lesson を省くと最新のレッスンへの報告になる. 振り返りでは出題元のレッスンを
        必ず渡す (flush_reports). 迷った / 言えたも送る: 音声レッスン側は言えなかった・
        迷った・言えたで次の復習を変える (issue #119)."""
        args = ["report", "--learner", str(self.learner_path(name))]
        if lesson is not None:
            args += ["--lesson", str(lesson)]
        for flag, ids in (
            ("--failed", failed),
            ("--hesitated", hesitated),
            ("--recalled", recalled),
            ("--sooner", sooner),
        ):
            if ids:
                args += [flag, ",".join(ids)]
        if sooner and sooner_reasons:
            # フォームで選んだ理由 (language-learning-audio #444): 「聞き取りにくい」は聞き取りの支援、「発音しにくい」は発音の手本.
            # 理由がなければ渡さない (音声レッスン側は従来どおり発音の手本)
            args += ["--sooner-reasons", ",".join(sooner_reasons)]
        if load:
            args += ["--load", load]
        if gaps:
            args += ["--gaps", ",".join(f"{i}={g}" for i, g in gaps.items())]  # 前回確かめてからの日数 (language-learning-audio #220)
        return args


# ---------------------------------------------------------------- files


def latest_plan(work: Path) -> Path | None:
    plans = sorted(work.glob("lesson-*.plan.json"))
    return plans[-1] if plans else None


def cleanup(work: Path) -> None:
    """生成物を消す (共有 TTS キャッシュは work の外にあるので残る)."""
    if not work.exists():
        return
    for p in work.iterdir():
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()


async def fit_upload(audio: Path, limit_bytes: int) -> Path | None:
    """上限を超えるなら ffmpeg でビットレートを落とす。収まらなければ None."""
    if audio.stat().st_size <= limit_bytes:
        return audio
    for bitrate in ("32k", "24k", "16k"):
        out = audio.with_name(f"{audio.stem}-{bitrate}.mp3")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(audio),
            "-ac", "1", "-codec:a", "libmp3lame", "-b:a", bitrate, str(out),
        )  # fmt: skip
        if await proc.wait() != 0:
            return None
        if out.stat().st_size <= limit_bytes:
            return out
    return None


SYNTH_RE = re.compile(r"synthesized (\d+)/(\d+)")
# 音声合成のサービスが断っている間にレンダラが stderr に出す行 (language-learning-audio #296):
#   「edge-tts: WSServerHandshakeError, retrying in 20s (2/3)」「edge-tts: service refusing (403), waiting 2 min (2/5)」
RETRY_RE = re.compile(r"edge-tts: .*?\((\d+)/(\d+)\)")
# 音声合成のサービスが断った失敗 (stderr の特徴): 一文で言い、全文はログに回す
REFUSAL_MARKERS = ("WSServerHandshakeError", "speech service refused", "service refusing", "NoAudioReceived")
REFUSAL_MESSAGE = "音声合成のサービスが応答を拒否しています。しばらく待ってからもう一度生成してください。"

# language-learning-audio #563/#575: the instructions' own voice (OpenAI's realtime model) fell back to the male native voice, the voice the
# learner asked to leave. The renderer says so on stderr, one line each, and the lesson still succeeds:
#   「speaker 'command': provider 'openai-realtime' cannot run (OPENAI_API_KEY is not set); said in the profile's voice」 (every instruction)
#   「warning: openai-realtime could not say 'Endurtaktu.' (…); said in the profile's voice」 (one line)
VOICE_FALLBACK_ALL_RE = re.compile(r"^speaker '([^']+)': provider '([^']+)' cannot run \((.*)\); said in the profile's voice$", re.M)
VOICE_FALLBACK_LINE_RE = re.compile(r"^warning: (\S+) could not say (['\"])(.*?)\2 \(.*\); said in the profile's voice$", re.M)
# language-learning-audio #578: a clip of the instructions' own voice is checked against the conversations' male voice (a cut clip,
# «Hlustaðu.» said as «staðu», is far shorter); when that voice cannot say the line, the clip is used unchecked:
#   「warning: openai-realtime could not check 'Hlustaðu.' against the profile's voice (…); used unchecked」
VOICE_UNCHECKED_RE = re.compile(r"^warning: (\S+) could not check (['\"])(.*?)\2 against the profile's voice \(.*\); used unchecked$", re.M)
VOICE_FALLBACK_SHOWN = 5


def voice_fallbacks(err: str) -> dict:
    """What a successful generation's stderr says fell back from a speaker's own voice: ``{"all": reason}`` when the provider could not run
    at all, ``{"lines": [...]}`` for the lines it could not say as written, ``{"unchecked": [...]}`` for the lines said in its voice with
    no check that the clip is whole (language-learning-audio #578); {} when there is none of these."""
    out: dict = {}
    # the renderer's progress («  synthesized 10/20 new lines») ends in «\r», not «\n»: a warning right after it starts no line until
    # «\r» is read as one (review of #233)
    err = err.replace("\r\n", "\n").replace("\r", "\n")
    if m := VOICE_FALLBACK_ALL_RE.search(err):
        out["all"] = m.group(3)
    lines = list(dict.fromkeys(m.group(3) for m in VOICE_FALLBACK_LINE_RE.finditer(err)))
    if lines:
        out["lines"] = lines
    unchecked = list(dict.fromkeys(m.group(3) for m in VOICE_UNCHECKED_RE.finditer(err)))
    if unchecked:
        out["unchecked"] = unchecked
    return out


def _shown(lines: list[str]) -> str:
    shown = "、".join(f"«{t}»" for t in lines[:VOICE_FALLBACK_SHOWN])
    more = f" ほか {len(lines) - VOICE_FALLBACK_SHOWN} 行" if len(lines) > VOICE_FALLBACK_SHOWN else ""
    return shown + more


def voice_fallback_message(fallback: dict) -> str:
    """The channel's note on the instructions' voice (#563): read in the conversations' male voice, all of them or some lines; and lines
    read in the instructions' voice whose clip could not be checked for a cut (language-learning-audio #578), one line each."""
    notes = []
    if "all" in fallback:
        notes.append(f"⚠️ 指示の声 (OpenAI) が使えなかったため ({fallback['all']})、今日の指示はすべて会話の男性の声で読まれています。")
    elif fallback.get("lines"):
        notes.append(f"⚠️ 次の指示は指示の声 (OpenAI) で読めなかったため、会話の男性の声で読まれています: {_shown(fallback['lines'])}")
    if fallback.get("unchecked"):
        notes.append(f"⚠️ 次の指示は、途中で切れていないかを確かめられないまま指示の声 (OpenAI) で読まれています: {_shown(fallback['unchecked'])}")
    return "\n".join(notes)


async def run_cli(
    cfg: LessonConfig,
    args: list[str],
    on_progress: Callable[[str], Awaitable[None]] | None = None,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """CLI を実行する。stderr の進捗行 (「synthesized 120/450 …」) を on_progress に渡し、
    cfg.timeout_min を超えたら止めて rc=-1 を返す."""
    proc = await asyncio.create_subprocess_exec(
        cfg.python,
        "-m",
        "audiolesson.cli",
        *args,
        cwd=str(cfg.lla_dir),
        env={**os.environ, **env} if env else None,  # 足す env はこのサブプロセスだけ (os.environ は変えない. issue #119)
        stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None
    if stdin is not None and proc.stdin is not None:
        proc.stdin.write(stdin.encode())
        await proc.stdin.drain()
        proc.stdin.close()
    err_chunks: list[bytes] = []

    async def read_stderr(stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(4096):
            err_chunks.append(chunk)
            lines = re.split(r"[\r\n]+", chunk.decode(errors="replace").strip())
            if on_progress and lines[-1]:
                await on_progress(lines[-1])

    try:
        out, _ = await asyncio.wait_for(
            asyncio.gather(proc.stdout.read(), read_stderr(proc.stderr)),
            timeout=cfg.timeout_min * 60,
        )
        await proc.wait()
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        err = b"".join(err_chunks).decode(errors="replace")
        return -1, "", f"{cfg.timeout_min:g} 分で終わらなかったので止めました。\n{err}"
    return (
        proc.returncode or 0,
        out.decode(errors="replace"),
        b"".join(err_chunks).decode(errors="replace"),
    )


class StatusMessage:
    """生成中の経過をチャンネルの 1 通のメッセージに書き換えて出す (間引いて編集)."""

    def __init__(self, channel: discord.abc.Messageable, interval: float = 15) -> None:
        self.channel = channel
        self.interval = interval
        self.message: discord.Message | None = None
        self.started = time.monotonic()
        self.last_edit = 0.0
        self.detail = ""
        self.synth = ""
        self.retry = ""

    def text(self, head: str = "生成中…") -> str:
        m, sec = divmod(int(time.monotonic() - self.started), 60)
        return f"{head}（経過 {m}:{sec:02d}）" + (
            f" {self.detail}" if self.detail else ""
        )

    async def start(self) -> None:
        self.message = await self.channel.send(self.text())

    async def update(self, line: str) -> None:
        match = SYNTH_RE.search(line)
        if match:
            self.synth = f"音声合成 {match[1]}/{match[2]}"
            self.retry = ""  # 進んだ: 断られていない
        elif (retry := RETRY_RE.search(line)) is not None:
            why = "403" if "403" in line or "WSServerHandshakeError" in line else "接続エラー"
            self.retry = f"再試行中（{why}、{retry[1]}/{retry[2]}）"
        self.detail = "・".join(x for x in (self.synth or ("音声合成" if self.retry else ""), self.retry) if x)
        if self.message is None or time.monotonic() - self.last_edit < self.interval:
            return
        self.last_edit = time.monotonic()
        try:
            await self.message.edit(content=self.text())
        except discord.DiscordException:
            pass

    async def finish(self, ok: bool) -> None:
        if self.message is not None:
            self.detail = ""
            try:
                await self.message.edit(
                    content=self.text("生成完了" if ok else "生成できませんでした")
                )
            except discord.DiscordException:
                pass


def _tail(text: str, limit: int = 1500) -> str:
    return text[-limit:] if len(text) > limit else text


_URL_RE = re.compile(r"[a-z]+://\S+", re.IGNORECASE)
_QUERY_RE = re.compile(r"\?[^\s'\"]*(?:token|connectionid|key|sig)[^\s'\"]*", re.IGNORECASE)
_PATH_RE = re.compile(r"(?<![\w:])(?:/[\w.\-]+){2,}/([\w.\-]+)")


def redact(text: str) -> str:
    """チャンネルに出す失敗の末尾から、URL (接続トークンの query を含む) とサーバのパスを消す (#111)."""
    text = _URL_RE.sub("<url>", text)
    text = _QUERY_RE.sub("?…", text)
    return _PATH_RE.sub(r"…/\1", text)


def is_speech_refusal(stderr: str) -> bool:
    """失敗が音声合成のサービスの拒否 (403 など) によるものか."""
    return any(m in stderr for m in REFUSAL_MARKERS)


def failure_message(rc_err: str) -> str:
    """生成に失敗したときにチャンネルへ出す文. 音声合成の拒否は一文、それ以外は末尾 (URL とパスを消したもの)."""
    if is_speech_refusal(rc_err):
        return f"生成に失敗しました: {REFUSAL_MESSAGE}"
    return f"生成に失敗しました:\n```\n{_tail(redact(rc_err))}\n```"


INSTRUCTIONS_QUESTION = (
    "これから、レッスンの指示（「繰り返してください」「聞いてください」など）を少しずつアイスランド語に置き換えていきます。いいですか？\n"
    "この設定は後から /lesson-configure で変えられます。"
)


class InstructionsView(discord.ui.View):
    """レッスンの指示をアイスランド語に置き換えるかの二択 (language-learning-audio #429). 本人だけが押せる. 押したら保存して、
    ボタンを外す."""

    def __init__(self, lessons: "Lessons", owner: int, name: str, timeout: float = 6 * 3600) -> None:
        super().__init__(timeout=timeout)
        self.lessons = lessons
        self.owner = owner
        self.name = name

    async def choose(self, interaction: discord.Interaction, value: str) -> None:
        if interaction.user.id != self.owner:
            await interaction.response.send_message("このボタンは本人だけが使えます。", ephemeral=True)
            return
        self.lessons.set_instructions(self.name, value)
        self.stop()
        await interaction.response.edit_message(
            content=f"{INSTRUCTIONS_QUESTION}\n→ 「{usersettings.INSTRUCTIONS[value]}」にしました。", view=None
        )

    @discord.ui.button(label=usersettings.INSTRUCTIONS["gradual"], style=discord.ButtonStyle.primary)
    async def gradual(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.choose(interaction, "gradual")

    @discord.ui.button(label=usersettings.INSTRUCTIONS["off"], style=discord.ButtonStyle.secondary)
    async def off(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.choose(interaction, "off")


class RetryView(discord.ui.View):
    """生成に失敗したメッセージの「もう一度生成」ボタン (#110): 振り返りも「できた前提」も使わずに同じ長さで生成し直す. そのレッスンの本人だけ.
    /lesson と同じ busy の守りがあるので、二重には走らない."""

    def __init__(self, lessons: "Lessons", name: str, minutes: float, timeout: float = 6 * 3600) -> None:
        super().__init__(timeout=timeout)
        self.lessons = lessons
        self.name = name
        self.minutes = minutes

    @discord.ui.button(label="もう一度生成", style=discord.ButtonStyle.primary)
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lessons = self.lessons
        if lessons.cfg.users.get(interaction.user.id) != self.name:
            await interaction.response.send_message("このボタンは本人だけが使えます。", ephemeral=True)
            return
        if lessons.is_busy(self.name):
            await interaction.response.send_message("前の /lesson がまだ進行中です。", ephemeral=True)
            return
        channel = interaction.channel
        if not isinstance(channel, discord.abc.Messageable):
            await interaction.response.send_message("このチャンネルには投稿できません。", ephemeral=True)
            return
        lessons.busy[self.name] = time.monotonic()
        try:
            await interaction.response.send_message("生成をやり直します…")
            await lessons.guarded(channel, lessons.regenerate(channel, self.name, self.minutes))
        finally:
            await lessons.release(self.name, channel)


# 終わった振り返りのあとにレッスンができていないとき、生成だけやり直すのは、その振り返りがこの期間内のとき. 長い休みのあとは振り返りから (#116)
REGENERATE_WITHIN = timedelta(days=2)

# ---------------------------------------------------------------- flow


class Lessons:
    def __init__(
        self, cfg: LessonConfig, today: Callable[[], date] = date.today
    ) -> None:
        self.cfg = cfg
        self.today = today
        self.record_saved: Callable[[], None] = lambda: None  # a lesson record was saved: the feedback sync (src/feedback_sync.py) runs soon
        # 進行中の /lesson: 名前 → 始めた時刻 (time.monotonic()). 解放し損ねても、上限を過ぎたら
        # 止まった記録として捨てる (#82)
        self.busy: dict[str, float] = {}
        # 進行中に届いたフィードバックの報告 (名前 → [(レッスン, 項目, 負荷)]). learner.json には鍵がないので、
        # 生成と並べて走らせず、/lesson が終わってから送る (language-learning-audio #218)
        self.deferred: dict[str, list[tuple[int, list[str], str | None, list[str]]]] = {}  # (lesson, sooner, load, sooner_reasons)

    def mark_generating(self, name: str, minutes: float) -> None:
        path = self.cfg.generating_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"date": self.today().isoformat(), "minutes": minutes}), "utf-8")

    def clear_generating(self, name: str) -> None:
        self.cfg.generating_path(name).unlink(missing_ok=True)

    def hinted_minutes(self, name: str) -> float | None:
        """失敗した生成の長さ (分) のヒント (``generating.json``). 判断には使わない: 判断はログと記録 (``unposted_review``)."""
        try:
            return float(json.loads(self.cfg.generating_path(name).read_text("utf-8"))["minutes"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    @staticmethod
    def _when(text: str) -> datetime | None:
        try:
            when = datetime.fromisoformat(text)
        except (TypeError, ValueError):
            return None
        return when if when.tzinfo else when.astimezone()  # 時刻帯のない記録はこの端末の時刻

    def unposted_review(self, name: str) -> bool:
        """終わった振り返りのあとに、まだレッスンができていないか (#116). 振り返りのログ (``review_log.jsonl``) の最後の finished の行が、
        レッスンの記録 (``lesson_manifests``) の最後の生成より新しく、REGENERATE_WITHIN 以内なら True. 失敗が #115 より前でも、
        振り返りが一度でも二度でも、何日またいでも同じに読める (報告はどの振り返りの生成の前にも済んでいる).
        途中で閉じた振り返り (finished でない) は数えない: 生成は始まっていない. /lesson-auto のレッスンも記録にあるので、レッスンに数える."""
        reviewed = max(
            (w for r in read_review_log(self.cfg.user_dir(name)) if r.get("finished") and (w := self._when(r.get("ts", ""))) is not None),
            default=None,
        )
        if reviewed is None or datetime.now().astimezone() - reviewed > REGENERATE_WITHIN:
            return False
        made: datetime | None = None
        for d in (self.cfg.user_dir(name) / feedback.MANIFESTS).glob("*/manifest.json"):
            try:
                w = self._when(json.loads(d.read_text("utf-8")).get("created_at", ""))
            except (OSError, ValueError):
                continue
            if w is not None and (made is None or w > made):
                made = w
        return made is None or reviewed > made

    def busy_limit(self) -> float:
        """/lesson の進行中でいられる上限 (秒): 振り返りの画面の待ち + 報告と生成 (それぞれ cfg.timeout_min が上限)."""
        return VIEW_TIMEOUT + 2 * self.cfg.timeout_min * 60

    def is_busy(self, name: str) -> bool:
        started = self.busy.get(name)
        if started is None:
            return False
        if time.monotonic() - started > self.busy_limit():
            logging.warning(f"{name} の /lesson が上限を過ぎても終わっていないので、進行中の記録を捨てます")
            self.busy.pop(name, None)
            return False
        return True

    async def release(self, name: str, channel: discord.abc.Messageable | None = None) -> None:
        """/lesson の進行中を外す. 先に、進行中に届いたフィードバックの報告を送る (busy のまま送るので、
        次の /lesson と並ばない. 正常な経路では run() が生成の前に送り済みで、ここは期限切れ・エラーの経路の
        後始末). 送れなかった分は残し、次の機会に送り直す."""
        try:
            await self.flush_deferred(name, channel)
        except Exception:
            logging.exception("先送りしたフィードバックの報告に失敗しました")
        finally:
            self.busy.pop(name, None)

    async def flush_deferred(self, name: str, channel: discord.abc.Messageable | None = None) -> None:
        """進行中に届いたフィードバックの報告を送る. 送れなければ残し (次の機会に送り直す)、channel があれば知らせる:
        即時の失敗と同じく、/lesson-feedback から送り直せば反映される."""
        pending = self.deferred.pop(name, [])
        for k, (lesson, ids, load, reasons) in enumerate(pending):
            if not await self._send_feedback(name, lesson, ids, load, reasons):
                self.deferred[name] = pending[k:] + self.deferred.get(name, [])
                if channel is not None:
                    try:
                        await channel.send(
                            "先送りしたフィードバックの報告が学習状態へまだ反映できていません"
                            "（次の /lesson で送り直します。もう一度 /lesson-feedback から送っても反映されます）。"
                        )
                    except Exception:
                        logging.exception("先送りの報告失敗の通知も送れませんでした")
                return

    async def ask_instructions(self, channel: discord.abc.Messageable, owner: int, name: str) -> None:
        """language-learning-audio #429 (owner, 2026-11-14): INSTRUCTIONS_ASK_FROM 回のレッスンを終えた人に、まだ答えていなければ
        レッスンの開始時に一度だけ聞く. 答えはこのレッスンの生成から使う (振り返りの間に答えることが多い). 答えなければ次の /lesson でまた聞き、
        その間は --instructions pending. 失敗してもレッスンは止めない."""
        try:
            if self.cfg.user_settings(name).instructions in usersettings.INSTRUCTIONS:
                return
            path = self.cfg.learner_path(name)
            done = json.loads(path.read_text("utf-8")).get("lessons_completed", 0) if path.exists() else 0
            if done < usersettings.INSTRUCTIONS_ASK_FROM:
                return
            await channel.send(INSTRUCTIONS_QUESTION, view=InstructionsView(self, owner, name))
        except Exception as e:
            logging.warning(f"指示の言語の質問を出せませんでした ({type(e).__name__})")

    async def withdraw_instructions(self, name: str, queue: ReviewQueue) -> list[str]:
        """language-learning-audio #429: 指示を「置き換えない」にした人の振り返りから、指示の表現 (audiolesson instructions) の問いを
        外す. 振り返りを選ぶ前に毎回 (設定を変えた直後の /lesson も). plan.json の withdrawn_items は次の生成のあとにしか来ない (#224 のレビュー:
        その間の振り返りに「Repeat.」→「Endurtaktu.」が出た). 読めなければ何もしない."""
        if self.cfg.user_settings(name).instructions != "off" or not queue.entries:
            return []
        try:
            rc, out, _ = await asyncio.wait_for(run_cli(self.cfg, ["instructions", self.cfg.curriculum]), timeout=60)
            if rc != 0:
                logging.warning(f"指示の表現を読めませんでした (rc={rc})")
                return []
            return queue.withdraw(json.loads(out)["items"])
        except Exception as e:
            logging.warning(f"指示の表現を読めませんでした ({type(e).__name__})")
            return []

    def set_instructions(self, name: str, value: str) -> None:
        settings = self.cfg.user_settings(name)
        settings.instructions = value
        usersettings.save(self.cfg.user_dir(name), settings)

    async def configure(
        self,
        interaction: discord.Interaction,
        minutes: float | None = None,
        new_list: str | None = None,
        order: str | None = None,
        explain: str | None = None,
        instructions: str | None = None,
        own_name: str | None = None,
        own_age: int | None = None,
        background: str | None = None,
        known: str | None = None,
    ) -> None:
        """/lesson-configure: 指定した項目だけ変えて保存し、今の設定を本人にだけ見せる. own_name「-」と own_age 0 は教材の人物に戻す (#428)."""
        name = self.cfg.users.get(interaction.user.id)
        if name is None:
            await interaction.response.send_message(
                "このコマンドは登録されたユーザーだけが使えます。", ephemeral=True
            )
            return
        if own_name is not None and own_name.strip() != "-" and not own.valid_name(own_name.strip()):
            await interaction.response.send_message("名前はラテン文字の1語で入れてください（例: Kenji）。「-」で教材の名前に戻ります。", ephemeral=True)
            return
        if own_age is not None and own_age != 0 and not usersettings.OWN_AGE_RANGE[0] <= own_age <= usersettings.OWN_AGE_RANGE[1]:
            await interaction.response.send_message("年齢は 1〜120 で入れてください。0 で教材の年齢に戻ります。", ephemeral=True)
            return
        settings = self.cfg.user_settings(name)
        changed = {
            k: v
            for k, v in (("minutes", minutes), ("new_list", new_list), ("order", order), ("explain", explain), ("instructions", instructions),
                         ("background", background), ("known", known))
            if v is not None
        }
        if own_name is not None:
            changed["own_name"] = None if own_name.strip() == "-" else own_name.strip()
        if own_age is not None:
            changed["own_age"] = None if own_age == 0 else own_age
        for k, v in changed.items():
            setattr(settings, k, v)
        if changed:
            usersettings.save(self.cfg.user_dir(name), settings)
        head = "設定を変更しました。" if changed else "今の設定です。"
        await interaction.response.send_message(
            f"{head}\n{settings.describe(self.cfg.known)}", ephemeral=True
        )

    @answers_on_failure("レッスンの準備に失敗しました。もう一度 /lesson を実行してください。")
    async def start(
        self,
        interaction: discord.Interaction,
        auto: bool = False,
        minutes: float | None = None,
    ) -> None:
        """minutes: 今回だけの長さ (/lesson の minutes). None ならその人の設定."""
        name = self.cfg.users.get(interaction.user.id)
        if name is None:
            await interaction.response.send_message(
                "このコマンドは登録されたユーザーだけが使えます。", ephemeral=True
            )
            return
        if self.cfg.channel_id and interaction.channel_id != self.cfg.channel_id:
            await interaction.response.send_message(
                f"<#{self.cfg.channel_id}> で実行してください。", ephemeral=True
            )
            return
        if self.is_busy(name):
            await interaction.response.send_message(
                "前の /lesson がまだ進行中です。", ephemeral=True
            )
            return
        channel = interaction.channel
        if not isinstance(channel, discord.abc.Messageable):
            await interaction.response.send_message(
                "このチャンネルには投稿できません。", ephemeral=True
            )
            return
        self.busy[name] = time.monotonic()
        handed_to_view = False
        try:
            # 外部処理を待つ前に、Discord の初回応答期限内に返事をする。
            await interaction.response.send_message("レッスンを準備しています…")
            await self.ask_instructions(channel, interaction.user.id, name)
            await self.flush_deferred(name)  # 進行中の記録が捨てられて残った報告 (is_busy)
            self.cfg.user_dir(name).mkdir(parents=True, exist_ok=True)
            m = minutes or self.cfg.user_settings(name).minutes
            if not auto and self.unposted_review(name):
                # 終わった振り返りのあとに、まだレッスンができていない (生成が失敗した. 一度でも二度でも): 振り返りをもう一度やらずに、生成だけやり直す (#110, #116)
                await interaction.edit_original_response(
                    content="前回の振り返りのあと、レッスンがまだできていません。生成だけやり直します。"
                )
                await self.guarded(channel, self.regenerate(channel, name, minutes or self.hinted_minutes(name) or m))
                return
            size = self.cfg.review_size(m)  # 振り返りの量はレッスンの長さに比例させる
            today = self.today()
            path = self.cfg.pending_path(name)
            queue = ReviewQueue.load(path, today)
            if await self.withdraw_instructions(name, queue):
                queue.save(path)  # 「置き換えない」: 指示の表現の問いを、振り返りを選ぶ前に外す (#224 のレビュー)
            if not auto and queue.drop_stale_new():
                queue.save(path)
            if not auto:
                await self.refine_queue(name, queue, today, path)
                await self.refresh_wording(queue, today, path, name)
            savings = None if auto else await self.review_savings(channel, name, m)
            keys = (
                []
                if auto
                else queue.select(today, size.questions, open_limit=size.open_limit, savings=savings)
            )
            if not keys:
                note = "（自動モード: 振り返りなし）" if auto else ""
                await interaction.edit_original_response(
                    content=f"レッスンを生成しています…{note}"
                )

                async def report_then_generate() -> None:
                    # 進行中に届いたフィードバックと、前回届かなかった報告があれば、生成の前に送る
                    await self.flush_deferred(name, channel)
                    if await self.flush_reports(channel, name, queue, path):
                        if not auto:
                            self.mark_generating(name, m)  # 失敗したらやり直しは振り返りを飛ばす (#110)
                        await self.generate_and_post(
                            channel, name, auto=auto, minutes=m
                        )

                await self.guarded(channel, report_then_generate())
                return
            cards: list[dict] = []
            picked_scenes: list[dict] = []
            rq: CardQueue | None = None
            sq: CardQueue | None = None
            if size.reading_cards > 0 or size.scene_cards > 0:
                sq, picked_scenes = await self.pick_scenes(
                    name, queue, today, channel, size=size
                )
                rq, cards = await self.pick_cards(
                    name,
                    queue,
                    today,
                    channel,
                    reserved=len(picked_scenes),
                    size=size,
                )
                shown = len(cards) + len(picked_scenes)
                if shown and size.questions > 0:
                    # 問いをカードの分だけ減らす: 振り返りの時間は増やさない
                    keys = queue.select(
                        today, size.questions - shown, open_limit=size.open_limit, savings=savings
                    )
            session = ReviewSession(
                queue,
                keys,
                path,
                today,
                cards,
                rq,
                self.cfg.reading_path(name),
                scenes=picked_scenes,
                scene_queue=sq,
                scene_path=self.cfg.scene_path(name),
                listen_path=self.cfg.listen_path(name),
            )

            async def finish(generate: bool) -> None:
                async def run() -> None:
                    # 振り返りの間に届いたフィードバックの報告は、この生成に間に合うよう、busy のまま先に送る
                    await self.flush_deferred(name, channel)
                    if not await self.flush_reports(channel, name, queue, path):
                        return
                    if generate:
                        self.mark_generating(name, m)  # 投稿できたら消す: 失敗したら /lesson とボタンが振り返りを飛ばす (#110)
                        await self.generate_and_post(channel, name, minutes=m)

                try:
                    try:
                        # 所要時間の記録は補助: 失敗しても報告と生成は続け、busy は必ず外す (#82)
                        log_review(
                            self.cfg.user_dir(name),
                            session.timing_record(
                                datetime.now().astimezone(), finished=session.done
                            ),
                        )
                    except Exception as e:
                        logging.warning(
                            f"振り返りの所要時間を記録できませんでした ({type(e).__name__})"
                        )
                    await self.guarded(channel, run())
                finally:
                    await self.release(name, channel)

            async def expire() -> None:
                await finish(False)  # 答えた分だけ報告し、生成はしない

            view = ReviewView(
                session, interaction.user.id, finish, expire, speak=self.speak
            )
            view.message = await interaction.edit_original_response(
                content=session.render(speak=True), view=view
            )
            handed_to_view = True
            # 前回届かなかった報告があれば、振り返りの間に送り直す (同じ queue を使うので、
            # その間に答えた分と食い違わない)
            await self.guarded(channel, self.flush_reports(channel, name, queue, path))
        finally:
            if not handed_to_view:
                await self.release(name, channel)


    def _card_room(
        self,
        queue: ReviewQueue,
        today: date,
        wanted: int,
        reserved: int = 0,
        size: usersettings.ReviewSize | None = None,
    ) -> int:
        """カードに使える枚数: wanted までで、必ず出す問い (直前のレッスンの新出と期限の来た未解決項目.
        なくても 1 問は残す) と先に決まったカード (reserved) と合わせて review_limit を超えない分."""
        size = size or self.cfg.review_size(self.cfg.minutes)
        if size.questions <= 0:
            return wanted
        required = queue.must_answer(today, open_limit=size.open_limit)
        room = size.questions - max(len(required), 1) - reserved
        return max(min(wanted, room), 0)

    async def pick_scenes(
        self,
        name: str,
        queue: ReviewQueue,
        today: date,
        channel: Any = None,
        size: usersettings.ReviewSize | None = None,
    ) -> tuple[CardQueue, list[dict]]:
        """今回の場面カード (size.scene_cards 枚まで). 読みカードより先に枠を取る. そのうち 1 枚は、まだ出していない
        聞き取りカードがあればそれ (language-learning-audio #672: 振り返りは増やさず、場面カードの枠を使う)."""
        size = size or self.cfg.review_size(self.cfg.minutes)
        sq = CardQueue.load(self.cfg.scene_path(name))
        n = self._card_room(queue, today, size.scene_cards, size=size)
        if n <= 0:
            return sq, []
        listen = listening.pick(await self.listen_deck(name, channel), listening.read_log(self.cfg.listen_path(name)))
        deck = await self.scene_deck(name, channel)
        picked = sq.select(deck, today, n - 1 if listen is not None else n)
        return sq, picked + ([listen] if listen is not None else [])

    async def listen_deck(self, name: str, channel: Any = None) -> list[dict]:
        """``audiolesson listen-cards`` の聞き取りカード (メモリ上だけ). 古い language-learning-audio でコマンドがなければ空."""
        if not self.cfg.learner_path(name).exists():
            return []
        with trip.resolve(self.cfg.trip_path(name), channel) as (source, _):
            args = ["listen-cards", self.cfg.curriculum, "--learner", str(self.cfg.learner_path(name)), "--known", self.cfg.known_for(name)]
            if source is not None:
                args += ["--trip", str(source.path)]
            return await self._deck(args, listening.parse_listen, "聞き取りカード")

    async def pick_cards(
        self,
        name: str,
        queue: ReviewQueue,
        today: date,
        channel: Any = None,
        reserved: int = 0,
        size: usersettings.ReviewSize | None = None,
    ) -> tuple[CardQueue, list[dict]]:
        """今回の読みカード (size.reading_cards 枚まで、場面カードの残りの枠で)."""
        size = size or self.cfg.review_size(self.cfg.minutes)
        n = self._card_room(queue, today, size.reading_cards, reserved, size=size)
        rq = CardQueue.load(self.cfg.reading_path(name))
        if n <= 0:
            return rq, []
        deck = await self.reading_deck(name, channel)
        return rq, rq.select(deck, today, n)

    async def reading_deck(self, name: str, channel: Any = None) -> list[dict]:
        """``audiolesson reading`` のデッキ (メモリ上だけ). 読めなければ空で、振り返りは
        問いだけで続ける. 旅程の地名が入りうるので、エラーの中身もログに出さない.
        旅程の設定を読めないときの案内は生成のときに出す."""
        with trip.resolve(self.cfg.trip_path(name), channel) as (source, _):
            args = ["reading", self.cfg.curriculum]
            if self.cfg.reading_own_places and source is not None:
                args += ["--trip", str(source.path)]
            return await self._deck(args, reading.parse_deck, "読みカード")

    async def scene_deck(
        self, name: str, channel: Any = None, learner: bool = True
    ) -> list[dict]:
        """``audiolesson scenes`` の場面カード (メモリ上だけ). learner: 学んだ項目で
        出題できるものだけ. 旅程の設定は季節 (season) のためだけに渡す."""
        with trip.resolve(self.cfg.trip_path(name), channel) as (source, _):
            return await self._scene_deck(name, source, learner)

    async def _scene_deck(
        self, name: str, source: trip.TripSource | None, learner: bool = True
    ) -> list[dict]:
        args = ["scenes", self.cfg.curriculum]
        if learner:
            args += ["--learner", str(self.cfg.learner_path(name))]
        if source is not None:
            args += ["--trip", str(source.path)]
        return await self._deck(args, scenes.parse_scenes, "場面カード")

    async def refine_queue(
        self, name: str, queue: ReviewQueue, today: date, path: Path
    ) -> None:
        """前のレッスンまでの問いを、一度だけ audiolesson refine-review で整える (language-learning-audio #239, #96): plan.json
        の review と同じ規則 (各表現を一度だけ、部分は全体を通して、同じ答えの問いは一つに). #254 より前の plan の問いは
        整っていないので、これをしないと「matinn」のような部分の問いがキューに残る. 読めなければ、保存したままにして次に
        もう一度試す."""
        if queue.refined >= REFINE_VERSION or not queue.entries:
            return
        review = [
            {"items": e.items, "prompt": e.prompt, "answer": e.answer}
            for e in queue.entries.values()
            if not e.bonus
        ]
        args = ["refine-review", self.cfg.curriculum, "--known", self.cfg.known_for(name), "-l", str(self.cfg.learner_path(name))]
        try:
            rc, out, _ = await asyncio.wait_for(
                run_cli(self.cfg, args, stdin=json.dumps({"review": review}, ensure_ascii=False)), timeout=60
            )
            if rc != 0:
                logging.warning(f"キューの問いを整えられませんでした (rc={rc})")
                return
            data = json.loads(out)
            questions, rows = data["review"], data["refined"]
        except Exception as e:
            logging.warning(f"キューの問いを整えられませんでした ({type(e).__name__})")
            return
        queue.apply_refinement(questions, rows, today, rewrite=True)
        unresolved = [row for row in rows if row.get("kind") == "transform_source_unresolved"]
        if unresolved:
            logging.warning("変換元を一意に復元できない復習問題が %d 件あります。要確認。", len(unresolved))
        queue.refined = REFINE_VERSION
        queue.save(path)

    async def refresh_wording(
        self, queue: ReviewQueue, today: date, path: Path, name: str | None = None
    ) -> None:
        """出す前に、1 項目だけの問いの問い方を今のコースの言い方に直す (language-learning-audio #73,
        #220): 保存した問い方は plan を作った時点のもので、その後コースが直っても古いままだった
        («Sleep.» → «to sleep»). ``audiolesson questions`` が読めなければ保存したままにする."""
        ids = [
            k
            for k, e in queue.entries.items()
            if not e.bonus and e.items == [k] and e.tier(today) < 5
        ]
        if not ids:
            return
        known = self.cfg.known_for(name) if name else self.cfg.known  # #643: in the language the learner's lessons are given in
        args = ["questions", self.cfg.curriculum, "--known", known, "--ids", ",".join(ids)]
        try:
            rc, out, _ = await asyncio.wait_for(run_cli(self.cfg, args), timeout=60)
            if rc != 0:
                logging.warning(f"問い方を読めませんでした (rc={rc})")
                return
            fresh = json.loads(out)
        except Exception as e:
            logging.warning(f"問い方を読めませんでした ({type(e).__name__})")
            return
        if queue.refresh_wording(fresh if isinstance(fresh, dict) else {}):
            queue.save(path)

    async def _deck(
        self, args: list[str], parse: Callable[[str], list[dict]], label: str
    ) -> list[dict]:
        try:
            rc, out, _ = await asyncio.wait_for(run_cli(self.cfg, args), timeout=60)
            if rc == 0:
                return parse(out)
            logging.warning(f"{label}を読めませんでした (rc={rc})")
        except Exception as e:
            logging.warning(f"{label}を読めませんでした ({type(e).__name__})")
        return []

    @contextlib.asynccontextmanager
    async def speak(self, card: dict) -> AsyncIterator[Path]:
        """カードの 🔊 の mp3. 公開デッキのカードはキャッシュし、自分の地名のカード
        (own) は一時ファイルにして送ったら消す."""
        voice = speech.profile_voice(self.cfg.lla_dir / self.cfg.profile)
        if card.get("own"):
            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / "reading.mp3"
                await speech.synthesize(card["text"], voice, out)
                yield out
            return
        cache = self.cfg.reading_tts_dir()
        cache.mkdir(parents=True, exist_ok=True)
        # 版はつなぎ方から決める (speech.PAUSE_S と TRIM): 間やクリップの切り方を変えたら、前の版のキャッシュは使わない (#106)
        key = self.reading_cache_key(voice, card["text"])
        out = cache / f"{key}.mp3"
        if not out.exists():
            tmp = cache / f"{key}.tmp.mp3"
            await speech.synthesize(card["text"], voice, tmp)
            tmp.replace(out)
        yield out

    @staticmethod
    def reading_cache_key(voice: str, text: str) -> str:
        """カードの音声のキャッシュキー. つなぎ方 (``speech.PAUSE_S``・``speech.TRIM``) が変わると別のキーになる."""
        return hashlib.sha1(f"v3|{speech.PAUSE_S}|{speech.TRIM}|{voice}|{text}".encode()).hexdigest()

    @staticmethod
    async def guarded(channel: discord.abc.Messageable, work: Awaitable[Any]) -> None:
        """想定外の例外もチャンネルに知らせる (ボタンのコールバックでは握りつぶされるため)."""
        try:
            await work
        except Exception as e:
            logging.exception("/lesson の処理中にエラーが発生しました")
            await channel.send(f"エラーが発生しました: {e}")

    async def flush_reports(
        self,
        channel: discord.abc.Messageable,
        name: str,
        queue: ReviewQueue,
        path: Path,
    ) -> bool:
        """キューに残っている報告を、出題元のレッスンごとに audiolesson report で送る.

        届いた分だけキューから消すので、失敗した分は次の /lesson で送り直す (一度届いた
        報告は二度送らない). 最新のレッスンが「報告済み」になるのは、そのレッスンの問いに
        答えたときだけ. すべて届けば True."""
        for lesson, outcome in queue.reports():
            args = self.cfg.report_args(
                name,
                outcome["failed"],
                lesson=lesson,
                hesitated=outcome["shaky"],
                recalled=outcome["ok"],
                gaps=queue.pending_gaps.get(lesson),
            )
            rc, out, err = await run_cli(self.cfg, args)
            sent_gaps = bool(queue.pending_gaps.get(lesson))
            if rc != 0 and sent_gaps and "unrecognized arguments: --gaps" in f"{err}\n{out}":
                # 生成側が --gaps をまだ知らない (submodule が遅れている): 結果だけ送り、その日数は手放す (レッスン生成は止めない)
                logging.warning("audiolesson report は --gaps を受け付けません: 日数なしで送り直します (その日数は手放します)")
                args = self.cfg.report_args(
                    name, outcome["failed"], lesson=lesson, hesitated=outcome["shaky"], recalled=outcome["ok"]
                )
                rc, out, err = await run_cli(self.cfg, args)
            if rc != 0:
                await channel.send(
                    f"レッスン{lesson}の結果を report できませんでした"
                    f"（次の /lesson で送り直します）:\n```\n{_tail(redact(err or out))}\n```"
                )
                return False
            queue.mark_reported(lesson, outcome)
            queue.save(path)
        return True

    async def report_feedback(
        self, name: str, lesson: int, ids: list[str], load: str | None, reasons: list[str] | None = None
    ) -> bool:
        """フィードバックの送信で選んだことを、1 回の report で音声レッスンへ報告する (language-learning-audio #218):
        「練習が足りなかった・覚えていない」の項目は早めにもう一度出す依頼 (--sooner, #81. 結果 (迷った・言えなかった)
        としては数えず、埋め込みの項目の判定や「報告済み」にも触れない. #222) で、負荷 (--load) はペースの入力.
        負荷だけの報告も「報告済み」にしない. flush_reports には載せない: 自動モードや、振り返りがそのレッスンから
        何も問わないときは、その道はそのレッスンを一度も報告しない. reasons はフォームの「難しかった理由」で、
        --sooner-reasons として渡す (language-learning-audio #444: 聞き取りにくいなら聞き取りの支援).

        /lesson が進行中なら送らずに取っておき、終わってから送る (learner.json に鍵はなく、生成と並べて走らせると
        書き込みが食い違う). 受け付けたか (取っておいた分も True)."""
        if not ids and not load:
            return True
        if self.is_busy(name):
            self.deferred.setdefault(name, []).append((lesson, list(ids), load, list(reasons or [])))
            return True
        # 送っている間も busy にする: その間に始まった /lesson (自動モードは振り返りなしで生成に進む) が、
        # 送信中の report と並ばないように. 送信中に届いた分は release() が続けて送る
        self.busy[name] = time.monotonic()
        try:
            return await self._send_feedback(name, lesson, ids, load, reasons)
        finally:
            await self.release(name)

    async def _send_feedback(
        self, name: str, lesson: int, ids: list[str], load: str | None, reasons: list[str] | None = None
    ) -> bool:
        args = self.cfg.report_args(name, [], lesson=lesson, sooner=ids, load=load, sooner_reasons=reasons)
        rc, out, err = await run_cli(self.cfg, args)
        if rc != 0:
            logging.error("フィードバックの report に失敗しました: %s", _tail(err or out))
        return rc == 0

    async def generate_and_post(
        self,
        channel: discord.abc.Messageable,
        name: str,
        auto: bool = False,
        minutes: float | None = None,
    ) -> None:
        """minutes: 今回だけの長さ. None ならその人の設定 (並び順と一覧のタイミングはいつも設定から)."""
        settings = self.cfg.user_settings(name)
        # 前のレッスンの新出表現の一覧を、フィードバックが来ないまま次の生成が始まるなら、ここで出す (#79)
        await newlist.release(
            channel, newlist.PendingLists(self.cfg.user_dir(name)).take_all()
        )
        lever_args, lever_warning = levers.from_topic(channel)
        if lever_warning:
            await channel.send(lever_warning)
        with trip.resolve(self.cfg.trip_path(name), channel) as (source, warning):
            if warning:
                await channel.send(warning)
            await self._generate_and_post(
                channel,
                name,
                auto,
                source,
                lever_args,
                settings=settings,
                minutes=minutes or settings.minutes,
            )

    async def _generate_and_post(
        self,
        channel: discord.abc.Messageable,
        name: str,
        auto: bool,
        source: trip.TripSource | None,
        lever_args: list[str] | None = None,
        settings: usersettings.UserSettings | None = None,
        minutes: float | None = None,
    ) -> None:
        settings = settings or self.cfg.user_settings(name)
        work = self.cfg.work_dir(name)
        cleanup(work)
        work.mkdir(parents=True, exist_ok=True)
        learner = self.cfg.learner_path(name)
        # 生成前の learner.json: レッスンの記録に残し、選ばれ方を後から再現できるように
        learner_before = learner.read_bytes() if learner.exists() else None
        args = self.cfg.generate_args(
            name,
            auto,
            source.path if source else None,
            lever_args,
            minutes=minutes or settings.minutes,
            order=settings.order,
            instructions=settings.instructions_arg(),
            own_args=own.generate_args(settings.own_name, settings.own_age),
            background=settings.background_arg(),
            known=settings.known,
        )
        if source is not None and str(source.path) not in args:
            source = None  # LESSON_EXTRA_ARGS の --trip が優先された
        try:
            status = StatusMessage(channel)
            await status.start()
            async with channel.typing():
                rc, out, err = await run_cli(self.cfg, args, status.update, env=self.cfg.speech_env())
            await status.finish(rc == 0)
            if rc != 0:
                logging.error("生成に失敗しました (%s): %s", name, err or out)  # 全文はログへ
                await channel.send(
                    failure_message(err or out),
                    **({} if auto else {"view": RetryView(self, name, minutes or settings.minutes)}),
                )
                return
            fallback = voice_fallbacks(err)
            if fallback:
                logging.warning("指示の声に注意があります (会話の声に戻った行、確かめられなかった行) (%s): %s", name, fallback)
            plan_path = latest_plan(work)
            if plan_path is None:
                await channel.send("生成結果 (plan.json) が見つかりませんでした。")
                return
            plan = json.loads(plan_path.read_text("utf-8"))
            manifest = self.save_manifest(
                name,
                work,
                plan,
                learner_before,
                trip.recorded_args(args, source),
                source.sha256 if source else None,
            )
            # 自動モードでも問いはキューに足す: 次に /lesson を使えばそこで振り返れる
            today = self.today()
            path = self.cfg.pending_path(name)
            queue = ReviewQueue.load(path, today)
            queue.add_from_plan(plan, today)
            queue.save(path)
            tomorrow = today + timedelta(days=1)
            if manifest:  # 確認待ちの内訳を記録のディレクトリに別ファイルで足す (数だけ, #123. manifest は変えない): サーバに入らなくても日々の読みで追える
                feedback.Ledger(self.cfg.user_dir(name)).save_extra(manifest, "review_backlog.json", queue.backlog_summary(tomorrow))
                if fallback:  # #563: どの指示が会話の声で読まれたかもエクスポートに載せる (翌日の振り返りで読める)
                    feedback.Ledger(self.cfg.user_dir(name)).save_extra(manifest, "voice_fallbacks.json", fallback)
            # 次の振り返りは、その人の既定の長さで見積もる
            size = self.cfg.review_size(settings.minutes)
            note = (
                ""
                if auto
                else review_note(queue, tomorrow, size.question_limit, size.open_limit)
            )
            owner = next((u for u, n in self.cfg.users.items() if n == name), 0)
            guide = [FEEDBACK_GUIDE] if manifest else []
            summary = await self.readiness_summary(name, source, today)
            if summary:
                guide.append(summary)
            await self.post(
                channel,
                work,
                plan,
                note,
                owner,
                manifest,
                guide,
                new_list=settings.new_list,
            )
            if fallback:
                await channel.send(voice_fallback_message(fallback))
            try:
                await self.post_case_frames(channel, name, plan)
            except Exception:  # review of #242: the lesson is posted; nothing the card does may keep it «generating»
                logging.exception("名詞の形の目安を出せませんでした")
            self.clear_generating(name)  # 投稿できた
        finally:
            cleanup(work)


    async def post_case_frames(self, channel: discord.abc.Messageable, name: str, plan: dict) -> None:
        """language-learning-audio #548 step 2: the anchor frames and the day's forms, as text, when a form not shown before is among the new
        items (``feedback.case_frame_card``). The forms shown are kept per user. A card that cannot be posted is logged, not retried."""
        path = self.cfg.user_dir(name) / feedback.CASE_FRAMES_SEEN
        try:
            seen = set(json.loads(path.read_text("utf-8"))) if path.exists() else set()
        except (OSError, ValueError):
            seen = set()
        card = feedback.case_frame_card(plan, seen)
        if card is None:
            return
        text, shown = card
        try:
            await channel.send(text)
        except Exception:
            logging.exception("名詞の形の目安を投稿できませんでした")
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(sorted(seen | set(shown)), ensure_ascii=False), "utf-8")
        except OSError:
            # review of #242: the lesson is posted; a card's record that cannot be written must not keep it «generating». The card may come
            # again next time, which is better than a learner locked out
            logging.exception("名詞の形の目安の記録を書けませんでした")

    async def regenerate(self, channel: discord.abc.Messageable, name: str, minutes: float) -> None:
        """失敗した生成のやり直し (#110): 振り返りも「できた前提」も使わず、報告が残っていれば先に送って、同じ長さで生成する."""
        queue = ReviewQueue.load(self.cfg.pending_path(name), self.today())
        await self.flush_deferred(name, channel)
        if await self.flush_reports(channel, name, queue, self.cfg.pending_path(name)):
            self.mark_generating(name, minutes)
            await self.generate_and_post(channel, name, minutes=minutes)

    async def readiness_summary(
        self, name: str, source: trip.TripSource | None, today: date
    ) -> str:
        """readiness_days 日ごとに、場面ごとの準備状況 (#129). 出したらその日を記録する.
        カードを読めなければ出さない (次のレッスンで出す)."""
        if self.cfg.readiness_days <= 0:
            return ""
        path = self.cfg.readiness_path(name)
        try:
            last = date.fromisoformat(json.loads(path.read_text("utf-8"))["last"])
        except (OSError, ValueError, KeyError, TypeError):
            last = None
        if last is not None and (today - last).days < self.cfg.readiness_days:
            return ""
        text = await self.readiness_text(name, source)
        heard = listening.weekly_line(listening.read_log(self.cfg.listen_path(name)), today, self.cfg.readiness_days)
        if heard:
            text = f"{text}\n{heard}" if text else heard  # #672: 現地の人の言うことが分かるか、自己評価でない指標
        if text:
            path.write_text(json.dumps({"last": today.isoformat()}), "utf-8")
        return text

    async def readiness_text(self, name: str, source: trip.TripSource | None) -> str:
        """場面ごとの準備状況 (日数の制限なし). カードを読めなければ空."""
        every = await self._scene_deck(name, source, learner=False)
        if not every:
            return ""
        met = await self._scene_deck(name, source, learner=True)
        queue = CardQueue.load(self.cfg.scene_path(name))
        return scenes.readiness(every, {c["id"] for c in met}, queue)

    async def review_savings(self, channel: discord.abc.Messageable, name: str, minutes: float) -> dict[str, float] | None:
        """#220: 次のレッスンを振り返りなしで作った dry run (`generate --dry-run --no-audio`) の plan.json の ``review_savings``: 項目 → 「言えた」でレッスンから削れる秒数.
        振り返りで定着を確かめる問いを、削れる時間の多い順に選ぶのに使う. 学習者の状態は書き換えない. 作れなかった (古い language-learning-audio、失敗、時間切れ)
        ときは None: 選び方は今まで通り (古い順)."""
        learner = self.cfg.learner_path(name)
        if not learner.exists():
            return None
        settings = self.cfg.user_settings(name)
        tmp = Path(tempfile.mkdtemp(prefix="review-savings-"))
        try:
            lever_args, _ = levers.from_topic(channel)
            # the CLI runs inside the with: a trip set in the channel topic is a temporary file that the with removes
            with trip.resolve(self.cfg.trip_path(name), channel) as (source, _warning):
                args = self.cfg.generate_args(name, False, source.path if source else None, lever_args, minutes=minutes, order=settings.order, instructions=settings.instructions_arg(),
                                              own_args=own.generate_args(settings.own_name, settings.own_age), background=settings.background_arg(),
                                              known=settings.known)
                args = [*args, "--dry-run", "--no-audio"]
                if "--out" in args:
                    args[args.index("--out") + 1] = str(tmp)
                rc, out, err = await asyncio.wait_for(run_cli(self.cfg, args, env=secrets_box.environment()), timeout=120)
            plan_path = latest_plan(tmp)
            if rc != 0 or plan_path is None:
                logging.warning("振り返りの順位づけ (dry run) を作れませんでした: %s", _tail(redact(err or out)))
                return None
            savings = json.loads(plan_path.read_text("utf-8")).get("review_savings")
            return {str(k): float(v) for k, v in savings.items()} if isinstance(savings, dict) else None
        except (asyncio.TimeoutError, OSError, ValueError):
            logging.warning("振り返りの順位づけ (dry run) を作れませんでした", exc_info=True)
            return None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    async def week(self, interaction: discord.Interaction, days: int = 7) -> None:
        """/lesson-week: 直近の信号を並べたレポート (src/weekly.py). 本人にだけ見える."""
        name = self.cfg.users.get(interaction.user.id)
        if name is None:
            await interaction.response.send_message(
                "このコマンドは登録されたユーザーだけが使えます。", ephemeral=True
            )
            return
        if self.cfg.channel_id and interaction.channel_id != self.cfg.channel_id:
            await interaction.response.send_message(
                f"<#{self.cfg.channel_id}> で実行してください。", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        days = min(max(days, 1), 60)
        text = weekly.build(self.cfg.user_dir(name), self.today(), days)
        detail = backlog_detail(ReviewQueue.load(self.cfg.pending_path(name), self.today()), self.today())
        if detail:
            text += f"\n確認待ちの内訳{detail}"
        await interaction.followup.send(text, ephemeral=True)
        with trip.resolve(self.cfg.trip_path(name), interaction.channel) as (source, _):
            readiness = await self.readiness_text(name, source)
        if readiness:
            await interaction.followup.send(readiness, ephemeral=True)

    def save_manifest(
        self,
        name: str,
        work: Path,
        plan: dict,
        learner_before: bytes | None,
        args: list[str],
        trip_sha256: str | None = None,
    ) -> str | None:
        """生成したレッスンの記録を残し、その ID (lesson-012 / 再生成なら lesson-012.2)
        を返す (フィードバックの紐付け先, issue #128). 失敗しても投稿は止めない (None).
        旅程のプロフィールは中身を残さず、どの版で生成したかだけ (sha256) を残す."""
        lla = version.head_commit(self.cfg.lla_dir)
        bot = version.INFO.bot
        try:
            d = feedback.Ledger(self.cfg.user_dir(name)).save_manifest(
                work,
                plan,
                learner_before,
                self.cfg.learner_path(name),
                {
                    # bot は動いている版、language-learning-audio は生成に使ったディスク上の版
                    "bot": bot.full if bot else None,
                    "lla": lla.full if lla else None,
                },
                args,
                datetime.now().astimezone(),
                trip_sha256=trip_sha256,
            )
        except OSError:
            logging.exception("レッスンの記録を保存できませんでした")
            return None
        self.record_saved()
        return d.name

    def _keep_new_list(
        self, owner: int, manifest: str, plan: dict, channel: Any, sent: Any
    ) -> None:
        """新出表現の一覧 (#79) は、フィードバックを送ったとき (送らなければ次の生成の始まり) に、この投稿への
        返信として出す: 聞く前に読まないため. 出すまで、ユーザーのディレクトリに置いておく."""
        name = self.cfg.users.get(owner)
        message_id = getattr(sent, "id", None)
        if name is None or message_id is None:
            return
        try:
            newlist.PendingLists(self.cfg.user_dir(name)).add(
                manifest,
                getattr(channel, "id", 0),
                message_id,
                newlist.list_text(plan["lesson_number"], plan.get("new_items", [])),
                plan["lesson_number"],
                owner=owner,
            )
        except OSError:
            logging.exception("新出表現の一覧を保存できませんでした")

    async def _send_new_list(self, channel: Any, sent: Any, plan: dict, owner: int = 0, manifest: str = "") -> None:
        """「レッスンと一緒に出す」: 投稿への返信として、すぐ一覧を出す. 出せなくても投稿は成功のまま."""
        items = plan.get("new_items", [])
        if not newlist.unique_items(items):
            return
        entry = {
            "channel": getattr(channel, "id", 0),
            "message": getattr(sent, "id", 0),
            "text": newlist.list_text(plan["lesson_number"], items),
            "owner": owner,
            "manifest": manifest,
        }
        await newlist.release(channel, [entry])

    async def post(
        self,
        channel: discord.abc.Messageable,
        work: Path,
        plan: dict,
        review: str = "",
        owner: int = 0,
        manifest: str | None = None,
        guide: list[str] | None = None,
        new_list: str = "after",
    ) -> None:
        """owner: レッスンを受けた人の Discord ID (フィードバックボタンを押せる人).
        manifest: レッスンの記録の ID. 記録がなければボタンは付けない.
        new_list: 新出表現の一覧を「before」ならすぐ返信で出し、「after」ならフィードバックまで取っておく
        (#79. その間は「新出表現をすぐ表示」ボタンでも出せる)."""
        before = new_list == "before"
        n = plan["lesson_number"]
        stem = work / f"lesson-{n:03d}"
        files = []
        audio_note = ""
        audio = next(
            (
                p
                for p in (stem.with_suffix(".mp3"), stem.with_suffix(".wav"))
                if p.exists()
            ),
            None,
        )
        if audio is not None:
            fitted = await fit_upload(
                audio, int(self.cfg.upload_limit_mb * 1024 * 1024)
            )
            if fitted is None:
                audio_note = (
                    "\n（音声がアップロード上限を超えたため添付できませんでした）"
                )
            else:
                name = f"lesson-{n:03d}{fitted.suffix}"
                files.append(discord.File(fitted, filename=name))
        transcript = stem.with_suffix(".transcript.md")
        if transcript.exists():
            files.append(discord.File(transcript))
        reviewed = len(plan.get("reviewed_items", []))
        minutes = plan.get("summary", {}).get("duration_s", 0) / 60
        text = (
            f"**レッスン {n}**（約{minutes:.0f}分）\n{newlist.count_text(plan)}\n"
            f"復習: {reviewed}項目" + (f"\n{review}" if review else "") + audio_note
        )
        if guide:
            text += "\n\n" + "\n".join(guide)
        try:
            if manifest:
                view = feedback.feedback_view(owner, manifest, list_button=not before)
                sent = await channel.send(text, files=files, view=view)
                if not before:
                    self._keep_new_list(owner, manifest, plan, channel, sent)
            else:
                sent = await channel.send(text, files=files)
            if before:
                await self._send_new_list(channel, sent, plan, owner, manifest or "")
        finally:
            for f in files:
                f.close()


def setup(
    client: discord.Client, config: Any, explain: Callable[[list[dict]], Awaitable[str]] | None = None
) -> Callable[[], Awaitable[None]] | None:
    """config に LESSON_ROOT と LESSON_USERS があれば /lesson, /lesson-configure, /lesson-auto,
    /lesson-feedback (-report, -export), /version と、レッスン投稿のボタン (フィードバック・新出表現をすぐ表示)
    を登録し、スラッシュコマンドを Discord に同期する関数を返す (on_ready で一度呼ぶ)."""
    cfg = LessonConfig.from_module(config)
    if cfg is None:
        logging.info("LESSON_ROOT / LESSON_USERS が未設定のため /lesson は無効です。")
        return None
    secrets_box.load(cfg.root)  # 封じた secrets (issue #119): 鍵がなければ作り、開けたらメモリに置く
    lessons = Lessons(cfg)
    # フィードバックを非公開のリポジトリへ (src/feedback_sync.py): 送信・解説の依頼・レッスンの記録のたびに、少し待ってから
    sync_feedback = feedback_sync.setup(config, cfg.root, list(cfg.users.values()), secrets_box.SECRETS.get(secrets_box.FEEDBACK_SYNC))
    kick = sync_feedback.kick if sync_feedback else (lambda: None)
    lessons.record_saved = kick
    fb = feedback.Feedback(
        cfg.users,
        cfg.user_dir,
        cfg.channel_id,
        report_feedback=lessons.report_feedback,
        explain=explain,
        wants_explain=lambda name: cfg.user_settings(name).explain == "on",
        speak=lambda text: lessons.speak({"text": text, "own": True}),  # a lesson's sentence may name the learner's own places: not cached
        changed=kick,
    )
    feedback.FeedbackButton.handler = fb
    feedback.PreviewButton.handler = fb
    newlist.list_view = feedback.preview_view
    newlist.NewListButton.users = cfg.users
    newlist.NewListButton.user_dir = cfg.user_dir
    client.add_dynamic_items(feedback.FeedbackButton, newlist.NewListButton, feedback.PreviewButton)
    tree = app_commands.CommandTree(client)
    guild = discord.Object(id=cfg.guild_id) if cfg.guild_id else None

    minute_choices = [
        app_commands.Choice(name=f"{m}分", value=m) for m in usersettings.MINUTES_CHOICES
    ]

    async def bot_public_key(interaction: discord.Interaction) -> None:
        """登録されたユーザーだけに、自分にだけ見える形で bot の公開鍵を出す. 公開鍵は秘密ではないが、渡す相手は絞る (issue #119)."""
        if interaction.user.id not in cfg.users:
            await interaction.response.send_message(
                "このコマンドは登録されたユーザーだけが使えます。", ephemeral=True
            )
            return
        try:
            text = secrets_box.public_key_b64(secrets_box.load_or_create_key(cfg.root))
        except ImportError:
            await interaction.response.send_message("PyNaCl が入っていないので鍵を作れません。", ephemeral=True)
            return
        await interaction.response.send_message(
            f"bot の公開鍵（リポジトリの変数 `BOT_PUBLIC_KEY` に入れます）:\n`{text}`", ephemeral=True
        )

    @app_commands.describe(
        minutes="今回だけのレッスンの長さ（省略すると /lesson-configure の設定）"
    )
    @app_commands.choices(minutes=minute_choices)
    async def lesson(
        interaction: discord.Interaction,
        minutes: app_commands.Choice[int] | None = None,
    ) -> None:
        await lessons.start(interaction, minutes=minutes.value if minutes else None)

    @app_commands.describe(
        minutes="レッスンの長さの目安",
        new_list="新出表現の一覧を出すタイミング",
        order="新出と既出の並び順",
        explain="フィードバックで「練習が足りなかった」表現を選んだあと、理由に合わせた解説を出すか",
        instructions="レッスンの指示（「繰り返してください」など）をアイスランド語に置き換えるか",
        own_name="自己紹介で言う自分の名前（1語、例: Kenji。「-」で教材の名前に戻す）",
        own_age="自己紹介で言う自分の年齢（教材にある年齢のときだけ使われます。0 で教材の年齢に戻す）",
        background="豆知識に日本との比較（銭湯、お土産など）を入れるか",
        known="レッスンの案内（指示・意味・豆知識）の言語。次のレッスンから。覚えた項目と復習の予定はそのまま",
    )
    @app_commands.choices(
        minutes=minute_choices,
        new_list=[
            app_commands.Choice(name=v, value=k) for k, v in usersettings.NEW_LIST.items()
        ],
        order=[
            app_commands.Choice(name=v, value=k) for k, v in usersettings.ORDER.items()
        ],
        explain=[
            app_commands.Choice(name=v, value=k) for k, v in usersettings.EXPLAIN.items()
        ],
        instructions=[
            app_commands.Choice(name=v, value=k) for k, v in usersettings.INSTRUCTIONS.items()
        ],
        background=[
            app_commands.Choice(name=v, value=k) for k, v in usersettings.BACKGROUND.items()
        ],
        known=[
            app_commands.Choice(name=v, value=k) for k, v in usersettings.KNOWN.items()
        ],
    )
    async def lesson_configure(
        interaction: discord.Interaction,
        minutes: app_commands.Choice[int] | None = None,
        new_list: app_commands.Choice[str] | None = None,
        order: app_commands.Choice[str] | None = None,
        explain: app_commands.Choice[str] | None = None,
        instructions: app_commands.Choice[str] | None = None,
        own_name: str | None = None,
        own_age: app_commands.Range[int, 0, 120] | None = None,
        background: app_commands.Choice[str] | None = None,
        known: app_commands.Choice[str] | None = None,
    ) -> None:
        await lessons.configure(
            interaction,
            minutes.value if minutes else None,
            new_list.value if new_list else None,
            order.value if order else None,
            explain.value if explain else None,
            instructions.value if instructions else None,
            own_name,
            own_age,
            background.value if background else None,
            known.value if known else None,
        )

    async def lesson_auto(interaction: discord.Interaction) -> None:
        await lessons.start(interaction, auto=True)

    lesson_option = app_commands.describe(
        lesson="レッスン番号（例: 12。再生成した記録は 12.2。省略すると最新）"
    )

    @lesson_option
    async def lesson_feedback(
        interaction: discord.Interaction, lesson: str | None = None
    ) -> None:
        await fb.open_form(interaction, lesson)

    @lesson_option
    async def feedback_report(
        interaction: discord.Interaction, lesson: str | None = None
    ) -> None:
        await fb.report(interaction, lesson)

    async def lesson_week(interaction: discord.Interaction, days: int = 7) -> None:
        await lessons.week(interaction, days)

    @lesson_option
    async def feedback_export(
        interaction: discord.Interaction, lesson: str | None = None
    ) -> None:
        await fb.export(interaction, lesson)

    for command in (
        app_commands.Command(
            name="lesson",
            description="前回の振り返りをして、次のレッスンを生成します",
            callback=lesson,
        ),
        app_commands.Command(
            name="lesson-configure",
            description="レッスンの長さ・新出表現の一覧のタイミング・並び順・フィードバック後の解説を設定します",
            callback=lesson_configure,
        ),
        app_commands.Command(
            name="lesson-auto",
            description="振り返りなしで次のレッスンを生成します（できた前提でペースが上がる）",
            callback=lesson_auto,
        ),
        app_commands.Command(
            name="lesson-feedback",
            description="レッスンの手応えを記録します（30秒ほど）",
            callback=lesson_feedback,
        ),
        app_commands.Command(
            name="lesson-feedback-report",
            description="レッスンのフィードバックの要約を表示します",
            callback=feedback_report,
        ),
        app_commands.Command(
            name="lesson-feedback-export",
            description="レッスンのフィードバックと記録一式を zip で添付します",
            callback=feedback_export,
        ),
        app_commands.Command(
            name="lesson-week",
            description="直近の振り返り・フィードバック・場面の準備状況を並べて表示します",
            callback=app_commands.describe(days="何日分か（既定 7、最大 60）")(
                lesson_week
            ),
        ),
        version.command(),
        app_commands.Command(
            name="bot-public-key",
            description="bot の公開鍵を表示します（secrets を封じて渡すためのもの。秘密ではありません）",
            callback=bot_public_key,
        ),
    ):
        tree.add_command(command, guild=guild)

    async def sync() -> None:
        kick()  # 起動時: 前回までに送れなかったフィードバックを送る
        # 失敗は呼び出し元へ渡し、成功したときだけ同期済みにする。
        synced = await tree.sync(guild=guild)
        logging.info(
            f"スラッシュコマンドを同期しました: {[c.name for c in synced]}"
        )

    return sync
