"""聞き取りカード (language-learning-audio #672): 相手の言葉を、レッスンでまだ聞いていない言い方で聞いて、意味を 4 つから選ぶ.

自己評価では偏りやすい「現地の人の言うことが分かるか」(O2) を、最初のタップで測る. カードは ``audiolesson listen-cards`` の
JSON をその場で読み、場面カードの枠を 1 つ使う. 最初のタップは見せた選択肢とともに答えを見せる前に listen_log.jsonl に残し、同じカードは二度と
出さない (自分の予定は持たない). 結果は音声レッスン側 (learner.json) には報告しない. 週に一度、過去 7 日の正答率を準備状況に添える.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path

LISTEN_LOG = "listen_log.jsonl"
KIND = "listen"
HINT = "🔊 で相手の言葉を聞いて、意味を選んでください（文字は答えの後で）"


def parse_listen(out: str) -> list[dict]:
    """``audiolesson listen-cards`` の出力. 選択肢が 4 つそろわないカードは捨てる."""
    cards = json.loads(out)
    if not isinstance(cards, list):
        raise ValueError("the listening cards are not a list")
    keep = []
    for c in cards:
        if not (isinstance(c, dict) and c.get("id") and c.get("say")):
            continue
        choices = c.get("choices")
        answer = c.get("answer")
        if isinstance(choices, list) and len(choices) == 4 and isinstance(answer, int) and 0 <= answer < 4:
            keep.append({**c, "kind": KIND})
    return keep


def read_log(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        lines = path.read_text("utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def pick(deck: list[dict], log: list[dict]) -> dict | None:
    """まだ出していないカードを 1 枚: 出した数の少ないテーマから、デッキの順に."""
    asked = {r.get("id") for r in log}
    per_theme: dict[str, int] = {}
    for r in log:
        per_theme[r.get("theme", "")] = per_theme.get(r.get("theme", ""), 0) + 1
    fresh = [c for c in deck if c["id"] not in asked]
    if not fresh:
        return None
    return min(fresh, key=lambda c: (per_theme.get(c.get("theme", ""), 0), deck.index(c)))


def record_tap(path: Path, card: dict, chosen: int, today: date, heard: bool = True) -> None:
    """最初のタップを 1 行足す (答えを見せる前). heard: このカードの音声が選ぶ前に届いた (False: 🔊 を押さなかった、
    音声を作れなかった、🔊 がなく文字を読んだ: 聞き取りの正答率には数えない). 書けなくても振り返りは止めない."""
    rec = {
        "date": today.isoformat(),
        "id": card["id"],
        "theme": card.get("theme", ""),
        "heard": heard,
        "chosen": chosen,
        "right": chosen == card["answer"],
        # 見せた選択肢そのもの: カリキュラムが変わって同じ ID のカードの選択肢が変わっても、この記録は同じに読める (#750 review)
        "choices": list(card["choices"]),
        "answer": card["answer"],
        "choices_key": card.get("choices_key", ""),
        "unknown_words": len(card.get("unknown_words") or []),
    }
    try:
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as e:
        logging.warning(f"聞き取りカードの結果を記録できませんでした ({type(e).__name__})")


def render(card: dict, n: int, total: int, chosen: int | None, speak: bool) -> str:
    """聞き取りカード 1 枚. 選ぶ前は (🔊 があれば) 文字を出さず、選択肢だけ. 選んだ後は文字と意味と正誤."""
    lines = [f"**場面 {n}/{total}**（聞き取り）"]
    if chosen is None:
        if speak:
            lines.append(HINT)
        else:
            lines.append(f"相手: «{card['say']}»")
            lines.append("意味を選んでください")
        lines += [f"{k + 1}. {m}" for k, m in enumerate(card["choices"])]
        return "\n".join(lines)
    right = card["answer"]
    lines.append(f"相手: «{card['say']}» — {card['choices'][right]}")
    if chosen == right:
        lines.append(f"✅ 正解（{right + 1}）")
    else:
        lines.append(f"❌ 選んだのは {chosen + 1}、正解は {right + 1}")
    return "\n".join(lines)


def weekly_line(log: list[dict], today: date, days: int = 7) -> str:
    """過去 days 日の最初のタップの正答率 (テーマ別). 文字を読んで選んだタップ (heard が False) は数えない:
    聞き取りの指標なので、音声が届いてから選んだタップだけ (#284 review). 1 枚もなければ空."""
    since = today - timedelta(days=days)
    recent = []
    for r in log:
        try:
            if date.fromisoformat(r["date"]) > since and r.get("heard", True):
                recent.append(r)
        except (KeyError, TypeError, ValueError):
            continue
    if not recent:
        return ""
    right = sum(1 for r in recent if r.get("right"))
    themes: dict[str, list[int]] = {}
    for r in recent:
        t = themes.setdefault(r.get("theme", "") or "?", [0, 0])
        t[0] += bool(r.get("right"))
        t[1] += 1
    detail = "・".join(f"{k} {a}/{b}" for k, (a, b) in sorted(themes.items()))
    return f"👂 **聞き取りカード**（過去{days}日）: 最初のタップで正解 {right}/{len(recent)}（{detail}）"
