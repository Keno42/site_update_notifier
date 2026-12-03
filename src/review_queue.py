"""Discord 振り返りのキュー (issue #31).

音声レッスン側の間隔反復 (learner.json) とは別に、「いつ Discord で自己申告を
求めるか」を管理する。問いは一度入ったら消さず、答えるまで unseen のまま残る。
1 回の振り返りは上限まで、優先度の高いものから出す。

単位は項目ではなく問い: «Ég vil fara heim.» のように複数の項目を一度に言う問いは
1 件で、その結果は含まれる項目すべてに当てはめる (どちらで詰まったかは分けられない).
同じ項目が別の問いにも入ることがある.

答えた結果のうち音声レッスン側 (audiolesson report) にまだ届いていないものは
``pending_reports`` に出題元のレッスンごとに、結果 (言えた / 迷った / 言えなかった) 別に
残し、報告できたら消す. 音声レッスン側はどれも別々に扱う (issue #119).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from pathlib import Path

FORMAT = "lesson-review-queue/2"
STATES = ("unseen", "ok", "shaky", "failed")
Report = dict[str, list[str]]  # 結果 ("failed" / "shaky" / "ok") → 項目


def empty_report() -> Report:
    return {"failed": [], "shaky": [], "ok": []}


# 結果ごとの次の確認までの日数。同じ結果が続くたびに次の値へ進む (最後の値で頭打ち)
INTERVALS: dict[str, tuple[int, ...]] = {
    "failed": (1,),
    "shaky": (1, 3, 7),
    "ok": (1, 3, 7, 14, 30),
}
# 聞いただけの文 (language-learning-audio #183 の bonus) の問いを、1 回の振り返りに何件まで出すか
MAX_BONUS_PER_REVIEW = 2
# これだけ期限を過ぎた問いは「言えなかった」と同じ優先度に上げる (新出が毎回あっても埋もれない)
PROMOTE_AFTER_DAYS = 7


def next_interval(result: str, streak: int) -> int:
    """``result`` が ``streak`` 回続いたときの、次の確認までの日数."""
    seq = INTERVALS[result]
    return seq[min(max(streak, 1), len(seq)) - 1]


def _also(q: dict) -> list[str]:
    """A question's other accepted answers (language-learning-audio's ``also``); [] from an older plan."""
    also = q.get("also")
    return [a for a in also if isinstance(a, str) and a] if isinstance(also, list) else []


def _literal(q: dict) -> str:
    """language-learning-audio #627: the answer's own words where they differ from its meaning («Ég hef það gott.»: "I have it good."); "" when the
    question has none (an older plan, or an item with no literal authored)."""
    literal = q.get("literal")
    return literal.strip() if isinstance(literal, str) else ""


def _listen(q: dict) -> str:
    """language-learning-audio #666: the line the card plays before the answer (an instruction in Icelandic, asked for what it means); "" for any
    other question, and from an older plan."""
    listen = q.get("listen")
    return listen.strip() if isinstance(listen, str) else ""


@dataclass
class Entry:
    items: list[str]
    prompt: str
    answer: str
    source_lesson: int
    state: str = "unseen"
    new: bool = False  # 新出項目の問いとして入った
    reviews: int = 0
    streak: int = 0  # 同じ結果が続いた回数
    last_reviewed: str | None = None
    due: str = ""
    # 音声レッスン側が未解決 (open) とした項目を含む問い (language-learning-audio #149).
    # 言えなかったと同じ優先度で出し、答えたら外す
    open: bool = False
    # 音声レッスン側で「試しに言ってもらっただけ」の文 (bonus). 言えたら加点、言えなくても何も起きない.
    # 一度だけ聞き、答えたら外す. 必ず答える問い (must_answer) にはしない
    bonus: bool = False
    # language-learning-audio (2026-11-26): ほかにも正解になる答え (plan の review の also、questions の also). 答えと一緒に見せる.
    # 別の正しい言い方をした人が「言えなかった」としないように
    also: list[str] = field(default_factory=list)
    # language-learning-audio #627: 答えの直訳 (意味と言葉が違う項目だけ). 答えと一緒に見せ、問いには載せない (先に見せると答えがわかってしまう)
    literal: str = ""
    # language-learning-audio #666: 🔊 で聞かせる文 (アイスランド語の指示. 意味を答える問い). ほかの問いは ""
    listen: str = ""

    def tier(self, today: date) -> int:
        """小さいほど先に出す. 期限前は 5.

        まだ答えていない新出の問いが最優先 (issue #119): 答えがなければ音声レッスン側は
        成功とみなすので、確かめずに済ませてしまわないよう、前回の新出を必ず先に聞く."""
        due = date.fromisoformat(self.due)
        if due > today:
            return 5
        if self.bonus:
            return 3  # 期限の来た 言えなかった / 未解決 / 新出のあと、普通の ok の復習より前
        if self.new and self.state == "unseen":
            return 0
        if self.state == "failed" or self.open:
            return 1
        tier = {"shaky": 2, "ok": 4}.get(self.state, 3)
        if tier > 1 and (today - due).days >= PROMOTE_AFTER_DAYS:
            tier = 1  # 長く待たされている
        return tier


def unaskable(entry: Entry) -> bool:
    """問いに埋まっていないテンプレートの «{» «}» が残っている (language-learning-audio #73: «{hour}»).
    次の plan か表示時の更新で言い直されるまで出さない."""
    return any(c in text for text in (entry.prompt, entry.answer) for c in "{}")


def key_for(items: list[str]) -> str:
    """問いのキー. 項目の並びには依らない: 同じ項目の問いを plan が別の並びで出しても (パターンの練習は «erud_thid_med, mjolk»、
    語の練習は «mjolk, erud_thid_med») 一つの問いのまま. 並びで別のキーにすると、答えた結果のある問いが新しい問いにまとめられて
    消えていた (language-learning-audio #626 で見つかった)."""
    return "+".join(sorted(items))


def _rekeyed(entries: dict[str, Entry]) -> dict[str, Entry]:
    """並びに依っていた古いキー («erud_thid_med+mjolk») を ``key_for`` のキーに付け替える (bonus の «bonus:<n>:…» も). 同じキーに
    なる問いが二つあれば、新しい結果のある方を残す: 答えたことのある方、最後に答えた日 (``last_reviewed``) が新しい方. 同じ日は
    どちらが後か分からない (日付だけで時刻がなく、答えた回数は問いごとに別々に数えている) ので、弱い方の結果 (言えなかった、迷った、
    言えたの順) を残す: 言えなかったを黙って消さない. それも同じなら先にあった方."""

    weakness = {"failed": 2, "shaky": 1, "ok": 0}

    def recency(e: Entry) -> tuple:
        return (e.state != "unseen", e.last_reviewed or "", weakness.get(e.state, 0))

    out: dict[str, Entry] = {}
    for k, e in entries.items():
        old = "+".join(e.items)
        new = k[: -len(old)] + key_for(e.items) if e.items and k.endswith(old) else k
        kept = out.get(new)
        if kept is None or recency(e) > recency(kept):
            out[new] = e
    return out


# 1 回の振り返りの問いのうち、期限の来た古い問い (答えたことのある問い) に必ず回す割合の分母 (3: 3 分の 1). 新出の確認と
# 未解決の確認が席を埋めても、古い項目が定着したかの確認が飢えないように (language-learning-audio #220)
RETENTION_SHARE = 3
# 前回確かめてからこれだけ (日) 空いた答えは、間隔つきで音声レッスン側へ報告する (#220)
MIN_GAP_DAYS = 3
# #220: 削れる時間で順位をつけるとき、1 問が削れるレッスン時間のこれ以上 (秒) を条件にする (1 問を確かめる手間は 15 秒ほど: それ以下なら確かめても得にならない)
SAVINGS_MIN = 15.0
# 定着の確認の席のうち、削れる時間の順にする割合の分母 (3: 3 分の 1 まで). 残りは古い順のまま: 7 日・14 日の定着の測定に偏らない標本を残す.
# 音声側の「間隔を延ばす」(language-learning-audio #331) を入れても、確かめた項目がレッスンで練習される回数は 10 レッスンで 14 → 13 回にしか減らなかった:
# 順位づけの得は 1 回分ほどなので、席の大半は測定に残す (bot #139 の確認)
RANKED_SHARE = 3
# 期限の来た (確認待ちの) 問いの上限. 1 週間の振り返りで聞ける数 (1 日 14 問 × 7) を超えたら、すでに何度も言えた問いの期限を先へ送る
BACKLOG_MAX = 100


# language-learning-audio #239: plan.json の review_refined のうち、問いが plan から消える種類 (部分の問いが全体の問いに
# 含まれた / 同じ答えの問いが一つにまとまった / 家のない部分が復習から外れた / 手がかりが答えそのものの問いが外れた #277)
DROPPING = ("beside_whole", "same_answer", "no_home", "trivial")
# キューを audiolesson refine-review で一度整えた印 (保存する). 規則が変わったら上げて、もう一度整える
REFINE_VERSION = 7  # 4: 変換問題に元の文を復元する。5: 答えに女性形・男性形のある問いに、期待する形を書く (language-learning-audio#375)。6: パターンだけで保存した文にも形を書き、話しかける相手に一致する文 («Ertu þreytt?») には書かず、答えも意味どおりの形に直す (language-learning-audio#385)。7: 言う問いとして入っている指示を、聞いて意味を答える問いに直す (部分と一緒の問いも. language-learning-audio#666)。対応するLLA修正の導入後に上げる。


def _norm(text: str) -> str:
    return text.strip().rstrip(".?!…").strip().lower()


@dataclass
class ReviewQueue:
    entries: dict[str, Entry] = field(default_factory=dict)
    # 出題元レッスン → まだ report していない結果別の項目. キーがあること自体が
    # 「このレッスンの問いに答えたが、まだ報告していない」を表す
    pending_reports: dict[int, Report] = field(default_factory=dict)
    # 古い plan の問いを audiolesson refine-review で整えた版 (0: まだ). REFINE_VERSION に届くまで一度やる (#96)
    refined: int = 0
    # 出題元レッスン → 項目 → その問いを前回確かめてから答えるまでの日数 (3 日以上). 音声レッスン側の ease が長い間隔のあとの「言えた」から
    # 学び、3 / 7 / 14 日後の定着率を数えるために、報告と一緒に送る (language-learning-audio #220)
    pending_gaps: dict[int, dict[str, int]] = field(default_factory=dict)

    # ---- 選ぶ ---------------------------------------------------------

    def latest_lesson(self) -> int:
        """キューに問いを足した最新のレッスン (直前に生成したレッスン)."""
        return max((e.source_lesson for e in self.entries.values()), default=0)

    def must_answer(self, today: date, open_limit: int | None = None) -> list[str]:
        """必ず出す問い: 直前のレッスンの、まだ答えていない新出の問いと、期限の来た未解決
        (open) 項目の問い (language-learning-audio #220). 通常の /lesson ではこれに全部答えるまで
        次のレッスンを生成しない (答えがなければ音声レッスン側は成功とみなすので、新出は必ず
        確かめる. 未解決の項目は言えたと確かめるまで閉じないので、毎回確かめる).

        未解決項目の問いは項目ごとに 1 件 (add_from_plan が open を付けた問い). 同じ日にもう一度
        失敗した問いは期限が明日になるので、二度は出ない. 波括弧の残った問いは出せない (``unaskable``).

        open_limit: 必須にする未解決項目の問いの上限 (短いレッスン, usersettings.open_limit). 古いレッスンの
        問いから. None ならすべて. 上限を超えた分も必須でないだけで、キューに残り select で選ばれうる."""
        latest = self.latest_lesson()
        new = [
            k
            for k, e in self.entries.items()
            if not unaskable(e)
            and e.new
            and e.state == "unseen"
            and e.source_lesson == latest
        ]
        opened = [
            k
            for k, e in self.entries.items()
            if not unaskable(e) and k not in new and e.open and e.tier(today) < 5
        ]
        if open_limit is not None:
            opened = sorted(opened, key=lambda k: self.entries[k].source_lesson)[
                : max(open_limit, 0)
            ]
        return new + opened

    def drop_stale_new(self) -> list[str]:
        """直前より前のレッスンの、答えないまま次のレッスンに進んだ新出の問いを外す
        (/lesson-auto を挟んだときなど). 音声レッスン側では成功とみなされ済みなので報告は
        要らない. 後の復習でその項目がまた出れば、通常の問いとしてキューに入り直す."""
        latest = self.latest_lesson()
        stale = [
            k
            for k, e in self.entries.items()
            if e.new and e.state == "unseen" and e.source_lesson < latest
        ]
        for k in stale:
            del self.entries[k]
        return stale

    def select(
        self,
        today: date,
        limit: int = 0,
        open_limit: int | None = None,
        savings: dict[str, float] | None = None,
    ) -> list[str]:
        """今回の振り返りで出す問いのキー. 必ず出す問い (must_answer: 直前のレッスンの未回答の新出と、期限の来た未解決項目) は
        limit を超えても全部、先頭に. limit > 0 なら残りを最大 limit 問まで、期限の来ている
        問いが足りなければ期限前の問いで埋める. limit = 0 なら期限の来ている問いすべて.
        ``savings`` (#220): 項目 → 「言えた」でレッスンから削れる秒数 (次のレッスンを振り返りなしで作った dry run の plan.json ``review_savings``).
        あれば、定着の確認の席の 3 分の 1 までを削れる時間の多い順 (SAVINGS_MIN 秒以上のもの) に、残りは今まで通り一番長く確かめていない順に出す:
        削れる順だけでは計画のある項目に偏り、7 日・14 日の定着の測定 (#218) の標本が偏る."""

        def order(k: str) -> tuple:
            e = self.entries[k]
            tier = e.tier(today)
            # 新出どうしは新しいレッスンから (前回の新出が上限で押し出されない)
            latest_first = -e.source_lesson if tier == 0 else 0
            return (
                tier,
                e.bonus,
                latest_first,
                e.due,
                e.last_reviewed or "",
            )  # 同じ tier では bonus が最後 (満席なら最初に外れる)

        required = sorted(self.must_answer(today, open_limit), key=order)
        rest = [k for k in sorted(self.entries, key=order) if k not in required]
        for k in rest:
            if unaskable(self.entries[k]) and self.entries[k].tier(today) < 5:
                logging.warning(f"振り返りの問いに {{…}} が残っているので出しません: {k}")
        rest = [k for k in rest if not unaskable(self.entries[k])]
        bonus_seen = 0
        kept = []
        for k in rest:  # bonus は 1 回に MAX_BONUS_PER_REVIEW 件まで
            if self.entries[k].bonus and self.entries[k].tier(today) < 5:
                bonus_seen += 1
                if bonus_seen > MAX_BONUS_PER_REVIEW:
                    continue
            kept.append(k)
        rest = kept
        if limit <= 0:
            return required + [k for k in rest if self.entries[k].tier(today) < 5]
        room = max(0, limit - len(required))
        reserve = min(room, limit // RETENTION_SHARE)
        # 定着の確認に回す席: 期限の来た、答えたことのある問いのうち、最後に確かめてから一番長いもの (#220)
        def holds_retention(k: str) -> bool:
            e = self.entries[k]
            return (
                e.tier(today) < 5
                and not e.bonus
                and not e.open
                and e.state in ("ok", "shaky")  # 言えなかった問いは tier で先に出る: この席は定着の確認のため
                and e.reviews >= 1
            )

        oldest = sorted((k for k in rest if holds_retention(k)), key=lambda k: (self.entries[k].last_reviewed or "", self.entries[k].due))
        aged = oldest[:reserve]
        if savings:
            def saved(k: str) -> float:
                return max((savings.get(i, 0.0) for i in self.entries[k].items), default=0.0)

            ranked = sorted((k for k in oldest if saved(k) >= SAVINGS_MIN), key=lambda k: (-saved(k), self.entries[k].last_reviewed or ""))
            n_ranked = min(len(ranked), reserve // RANKED_SHARE)  # 席の 3 分の 2 以上は測定のために古い順のまま
            aged = ranked[:n_ranked]
            aged += [k for k in oldest if k not in set(aged)][: reserve - n_ranked]
        picked = set(aged)
        chosen = aged + [k for k in rest if k not in picked][: room - len(aged)]
        return required + sorted(chosen, key=order)

    def defer_backlog(self, today: date, maximum: int = BACKLOG_MAX) -> list[str]:
        """期限の来た問いが ``maximum`` を超えたら、すでに何度も言えた問い (ok が続いている) の期限を先へ送る (#220).
        1 週間の振り返りで聞けない数のまま積み上げない: 積み上がるほど新しい確認が古い問いに埋もれる. 外すのではなく送る:
        外すと、次の plan がその項目を出したときに履歴のない新しい問いとして戻ってきて (連続 ok も確認回数も消えて)、
        一番よく知っている項目ほど明日の席に戻り、どの plan も出さない項目は二度と確かめられない. 送るだけなら連続 ok も
        確認回数もそのままで、plan が出しても ``add_from_plan`` は足し直さない.

        送る先は 14 日後から 14 日幅にずらす (一日に戻ってこない). 対象は bonus・新出・未解決・言えなかった / 迷った問いではなく、
        確かめるほど価値の低い順 (連続 ok が長く、確認回数が多い順). そのあとに、1回だけ言えた問い (新出の翌日の確認が答えになったもの。
        直近に答えた順: 古いものは期限のまま残し、振り返りの席が長い間隔を測る) も送る (#133). 送った問いのキーを返す."""
        due = [
            k
            for k, e in self.entries.items()
            if e.tier(today) < 5 and not unaskable(e)
        ]
        excess = len(due) - maximum
        if excess <= 0:
            return []
        def candidates(min_reviews: int, max_reviews: int | None = None) -> list[str]:
            # ``new`` is not an exclusion: it is set when a new item's question enters the queue and never cleared, so an answered one (state ok) is exactly the
            # next-day check that has been confirmed; an unanswered new-item check is not ``ok`` (#133 review)
            return [
                k
                for k in due
                if self.entries[k].state == "ok"
                and not self.entries[k].open
                and not self.entries[k].bonus
                and self.entries[k].reviews >= min_reviews
                and (max_reviews is None or self.entries[k].reviews <= max_reviews)
            ]

        trusted = sorted(candidates(2), key=lambda k: (-self.entries[k].streak, -self.entries[k].reviews, self.entries[k].due))
        # #133: then the ones answered once (the next-day check was the answer: 109 of 151 in lesson 25's export), the most recent first;
        # the oldest stay due, so the retention seats keep sampling long gaps
        once = sorted(candidates(1, 1), key=lambda k: self.entries[k].last_reviewed or "", reverse=True)
        trusted = (trusted + once)[:excess]
        for n, k in enumerate(trusted):
            self.entries[k].due = (today + timedelta(days=14 + n % 14)).isoformat()
        if trusted:
            logging.info(f"確認待ちが {len(due)} 件になったので、定着した問い (言えた×2+ と、1回で言えた問い) の期限を {len(trusted)} 件先へ送りました")
        return trusted

    def due_count(self, today: date) -> int:
        return sum(
            1 for e in self.entries.values() if e.tier(today) < 5 and not unaskable(e)
        )

    def backlog_parts(self, today: date) -> dict[str, int]:
        """期限の来た (確認待ちの) 問いの内訳 (#123). 合計は ``due_count`` と一致する. 数だけで項目は含まない.
        一つの問いは一つの部分にだけ数える: 新出の確認 → 未解決 → 迷った/言えなかった → bonus → 未出題 → 1回 → 言えた×2+."""
        parts: Counter[str] = Counter()
        for e in self.entries.values():
            if e.tier(today) >= 5 or unaskable(e):
                continue
            if e.new and e.state == "unseen":
                parts["新出"] += 1
            elif e.open:
                parts["未解決"] += 1
            elif e.state in ("shaky", "failed"):
                parts["迷った/言えなかった"] += 1
            elif e.bonus:
                parts["試しの文"] += 1
            elif e.reviews == 0:
                parts["未出題"] += 1
            elif e.reviews == 1:
                parts["1回"] += 1
            else:
                parts["言えた×2+"] += 1
        order = ("未出題", "1回", "言えた×2+", "迷った/言えなかった", "未解決", "新出", "試しの文")
        return {k: parts[k] for k in order if parts[k]}

    def backlog_summary(self, today: date) -> dict:
        """エクスポート用: 期限の来た数、内訳、全体の数 (これから先に回した分を含む). 数だけ."""
        return {
            "due": self.due_count(today),
            "parts": self.backlog_parts(today),
            "total": len(self.entries),
        }

    # ---- 更新する -------------------------------------------------------

    def record(self, key: str, result: str, today: date) -> None:
        """1 問の結果. その問いの状態と次の期限だけを変える."""
        if result not in INTERVALS:
            raise ValueError(result)
        e = self.entries[key]
        if e.last_reviewed:
            gap = (today - date.fromisoformat(e.last_reviewed)).days
            if gap >= MIN_GAP_DAYS:
                gaps = self.pending_gaps.setdefault(e.source_lesson, {})
                for i in e.items:
                    gaps[i] = gap
        first = e.reviews == 0  # also an open item's first question: LLA closes the item on that answer either way, so the 3 days cost nothing
        e.streak = e.streak + 1 if e.state == result else 1
        if first and result == "ok":
            e.streak = 2  # #133: the next-day check of a new item is the first answer; its «言えた» starts at the second step (3 days, then 7), as scene cards do (#95)
        e.open = False
        e.state = result
        e.reviews += 1
        e.last_reviewed = today.isoformat()
        e.due = (today + timedelta(days=next_interval(result, e.streak))).isoformat()
        ids = self.pending_reports.setdefault(e.source_lesson, empty_report())[result]
        ids += [i for i in e.items if i not in ids]

    def record_bonus(self, key: str, result: str) -> None:
        """bonus の問いの結果 (#183). 言えた (ok) だけを音声レッスン側へ報告する: その項目は
        「言えた」で、音声レッスン側が 1 回の成功として数える. 迷った / 言えなかったは何も報告せず
        (音声レッスン側には何も起きない). どちらでも問いは外す: 一度だけ聞く."""
        if result not in INTERVALS:
            raise ValueError(result)
        e = self.entries.pop(key)
        if result == "ok":
            ids = self.pending_reports.setdefault(e.source_lesson, empty_report())["ok"]
            ids += [i for i in e.items if i not in ids]

    def drop_stale_bonus(self, latest: int) -> list[str]:
        """答えないまま次の plan が来た bonus の問いを外す (積み上がらない)."""
        stale = [
            k for k, e in self.entries.items() if e.bonus and e.source_lesson < latest
        ]
        for k in stale:
            del self.entries[k]
        return stale

    # ---- 音声レッスン側への報告 -------------------------------------------

    def reports(self) -> list[tuple[int, Report]]:
        """まだ届いていない報告: (出題元レッスン, 結果別の項目) をレッスン順に."""
        return [
            (n, {k: list(v) for k, v in r.items()})
            for n, r in sorted(self.pending_reports.items())
        ]

    def mark_reported(self, lesson: int, sent: Report) -> None:
        """``lesson`` の報告が届いた. 送った後に増えた分 (報告中に答えた問い) は残す. 日数 (--gaps) は、付けずに送ったときも手放す (#127):
        日数はその答えについて測ったもので、答えの結果が日数なしで届いたら、もう何も表さない (残すと、次の短い日数に古い長い日数が居座る)."""
        gaps = self.pending_gaps.get(lesson, {})
        for ids in sent.values():
            for i in ids:
                gaps.pop(i, None)
        if not gaps:
            self.pending_gaps.pop(lesson, None)
        pending = self.pending_reports.get(lesson, empty_report())
        left = {
            k: [i for i in ids if i not in sent.get(k, [])]
            for k, ids in pending.items()
        }
        if any(left.values()):
            self.pending_reports[lesson] = left
        else:
            self.pending_reports.pop(lesson, None)

    def withdraw(self, items) -> list[str]:
        """language-learning-audio #429: ``items`` の問いをキューから外す (指示を「置き換えない」を選んだときの指示の表現). 外したキーを返す."""
        gone = set(items)
        keys = [k for k, e in self.entries.items() if gone & set(e.items)]
        for k in keys:
            del self.entries[k]
        return keys

    def add_from_plan(self, plan: dict, today: date) -> int:
        """生成したレッスンの問いを足す. 既存の問いは削除しない.

        新出項目の問いはすぐ (同じ日の次の /lesson でも) 出す. 復習した項目の問いは、その項目がまだ一度も
        キューに入っていない (Discord で確かめる機会がなかった) ときだけ足す.
        既存の問いを plan がもう一度出してきたら、問い方 (prompt / answer) だけ新しい方に直す
        (期限・結果・source_lesson はそのまま: language-learning-audio #73).
        未解決 (open) の項目 (plan の open_items と open_not_fitted) は、すべて振り返りで確かめる
        (``_ask_open_items``). 足した数を返す."""
        # language-learning-audio #429: レッスンが扱わなくなった項目 (指示を「置き換えない」を選んだときの指示の表現) の問いはもう出さない
        self.withdraw(plan.get("withdrawn_items") or [])
        new_ids = {i["id"] for i in plan.get("new_items", [])}
        open_ids = set(plan.get("open_items") or []) | set(
            plan.get("open_not_fitted") or []
        )
        self.drop_stale_bonus(plan["lesson_number"])
        queued = {i for e in self.entries.values() if not e.bonus for i in e.items}
        added = 0
        bonus_added = 0
        for q in plan.get("review", []):
            items = list(q.get("items") or [])
            if not items:
                continue
            if q.get("bonus"):
                # 聞いただけの文 (#183): 別の問いに同じ項目があっても独立した問いとして足し、明日出す
                key = f"bonus:{plan['lesson_number']}:{key_for(items)}"
                if key not in self.entries and bonus_added < MAX_BONUS_PER_REVIEW:
                    self.entries[key] = Entry(
                        items=items,
                        prompt=q["prompt"],
                        answer=q["answer"],
                        source_lesson=plan["lesson_number"],
                        due=(today + timedelta(days=1)).isoformat(),
                        bonus=True,
                        also=_also(q),
                        literal=_literal(q),
                        listen=_listen(q),
                    )
                    bonus_added += 1
                    added += 1
                continue
            key = key_for(items)
            is_open = bool(open_ids & set(items))
            if key in self.entries:
                entry = self.entries[key]
                if q.get("answer"):
                    entry.also = _also(q)  # the plan's answer and its other right answers go together (none from an older plan)
                    entry.literal = _literal(q)
                    entry.listen = _listen(q)  # language-learning-audio #666: and what the card plays (an instruction asked for what it means)
                entry.prompt = q.get("prompt") or entry.prompt
                entry.answer = q.get("answer") or entry.answer
                continue
            is_new = bool(new_ids & set(items))
            if not is_new and not is_open and set(items) <= queued:
                continue  # どの項目もすでに確認の予定がある
            due = (today if is_new else today + timedelta(days=1)).isoformat()
            self.entries[key] = Entry(
                items=items,
                prompt=q["prompt"],
                answer=q["answer"],
                source_lesson=plan["lesson_number"],
                new=is_new,
                due=due,
                also=_also(q),
                literal=_literal(q),
                listen=_listen(q),
            )
            queued.update(items)
            added += 1
        # language-learning-audio #239: plan が出さなくなった問い (全体に含まれた部分、同じ答え、家のない部分) を、前のレッスンの
        # 古い問いのままキューに残さない. 全体の問いが入っていなければ入れ、外した問いの期限と open を引き継ぐ
        self.apply_refinement(plan.get("review", []), plan.get("review_refined") or [], today)
        if "open_items" in plan or "open_not_fitted" in plan:
            self._ask_open_items(open_ids, today)
        self.defer_backlog(today)
        return added

    def apply_refinement(
        self, questions: list[dict], rows: list[dict], today: date, rewrite: bool = False
    ) -> int:
        """audiolesson の ``review_refined`` (``rows``: {"items", "kind"}) と、整えたあとの問い (``questions``) をキューに当てる
        (site_update_notifier#96, language-learning-audio #239).

        1. ``DROPPING`` の行の項目をキーにした問い (bonus 以外) を外す.
        2. 外した問いの項目を含む問いが、キューになければ入れる (外した問いのうち一番早い期限と open を引き継ぐ). すでにあれば
           (同じ答えの問いが別のキーで入っていれば、項目を足したキーに付け替えて) 期限は早い方、open はどちらか.
        3. ``rewrite``: 整えた問いの問い方 (prompt / answer) で、同じキーの問いを書き直す (キューを一度整えるとき. plan のときは
           ``add_from_plan`` がすでに書き直している).

        結果 (state / streak) は項目ごとに音声レッスン側が持つので、外した問いのものは移さない. 変えた件数を返す."""
        changed = 0
        removed: list[Entry] = []
        for row in rows:
            if row.get("kind") not in DROPPING:
                continue
            gone = self.entries.get(key_for(list(row.get("items") or [])))
            if gone is not None and not gone.bonus:
                removed.append(self.entries.pop(key_for(list(row.get("items") or []))))
                changed += 1
        for q in questions:
            items = list(q.get("items") or [])
            prompt, answer = q.get("prompt"), q.get("answer")
            if not items or q.get("bonus") or not isinstance(prompt, str) or not isinstance(answer, str):
                continue
            key = key_for(items)
            mine = [r for r in removed if set(r.items) <= set(items)]
            entry = self.entries.get(key)
            # 同じ答えの問いが、項目の少ないキーで入っている: 一つにまとめる (全体の問いがまだなければ、その問いを項目を足したキーに付け替える)
            same = [
                k
                for k, e in self.entries.items()
                if k != key and not e.bonus and _norm(e.answer) == _norm(answer) and set(e.items) <= set(items)
            ]
            for k in same:
                other = self.entries.pop(k)
                changed += 1
                if entry is None:
                    entry = other
                    entry.items = items
                    self.entries[key] = entry
                else:
                    mine.append(other)  # its due and open go to the question that stays
            if entry is None:
                if not mine:
                    continue
                entry = Entry(
                    items=items,
                    prompt=prompt,
                    answer=answer,
                    source_lesson=max(r.source_lesson for r in mine),
                    due=min(r.due for r in mine) or today.isoformat(),
                    also=_also(q),
                    literal=_literal(q),
                    listen=_listen(q),
                )
                self.entries[key] = entry
                changed += 1
            for r in mine:
                if r.due and (not entry.due or r.due < entry.due):
                    entry.due = r.due
                entry.open = entry.open or r.open
            # language-learning-audio #666: an instruction queued as a line to say is asked for what it means, its line played
            if rewrite and (entry.prompt, entry.answer, entry.listen) != (prompt, answer, _listen(q)):
                if entry.answer != answer:
                    entry.also = _also(q)  # another answer: the old one's other right answers are not this one's (review of #246)
                    entry.literal = _literal(q)  # and its own words are not this one's (#627)
                entry.prompt, entry.answer, entry.listen = prompt, answer, _listen(q)
                changed += 1
            if entry.answer == answer and "literal" in q:
                entry.literal = _literal(q)  # #627: the answer's own words reach a question queued before they were authored
            if entry.answer == answer and "also" in q:
                entry.also = _also(q)
        return changed

    def refresh_wording(self, fresh: dict[str, dict]) -> int:
        """1 項目だけの問い (キーが項目 ID) のうち、古くなったものだけ今の言い方 (``fresh`` = {ID: {"prompt",
        "answer", "cues", "listen"}}, audiolesson questions の出力) に置き換える. 古いのは (1) 聞けない問い (波括弧が残る)、
        (2) 答えが今の答えと同じ (= 単語だけを聞く問い) で、問い方が今の言い方 (cues) のどれでもないもの、
        (3) 聞かせる文 (listen) が今と違うもの: 問いの種類が変わった (language-learning-audio #666: 言う指示が、聞いて意味を答える問いに).
        1 項目をキーにした文の問い (答えが文) は、文で復習する原則 (§9) と plan の言い方 (#73) のまま残す.
        期限・結果・source_lesson・open はそのまま. 直した数を返す."""
        changed = 0
        for key, now in fresh.items():
            e = self.entries.get(key)
            if e is None or e.bonus or e.items != [key] or not isinstance(now, dict):
                continue
            prompt, answer = now.get("prompt"), now.get("answer")
            if not (isinstance(prompt, str) and isinstance(answer, str) and prompt and answer):
                continue
            if e.answer == answer and "literal" in now:
                e.literal = _literal(now)  # #627: an answer's own words reach a question queued before they were authored
            if e.answer == answer and "also" in now:
                e.also = _also(now)  # the other right answers reach a question queued before they existed (2026-11-26)
            cues = now.get("cues")
            cues = [c for c in cues if isinstance(c, str)] if isinstance(cues, list) else []
            # 聞けない問いは文の答えでも言い直す (そのままでは出せない. 普通は次の plan の B3 が先に直す).
            # cues が無い (古い LLA) ときは、今の問い方を知らないので、聞けない問いだけ直す
            stale_bare = bool(cues) and e.answer == answer and e.prompt not in cues
            # an older LLA says nothing of listen: nothing to compare, the card stays as it is
            listen = _listen(now) if "listen" in now else e.listen
            if not (unaskable(e) or stale_bare or e.listen != listen):
                continue
            if (e.prompt, e.answer, e.listen) != (prompt, answer, listen):
                if e.answer != answer:
                    e.also = _also(now)  # the answer and its other right answers change together (review of #246)
                    e.literal = _literal(now)
                e.prompt, e.answer, e.listen = prompt, answer, listen
                changed += 1
        return changed

    def _ask_open_items(self, open_ids: set[str], today: date) -> None:
        """未解決の項目は、レッスンで練習したものも入りきらなかったものも、次の振り返りで一度確かめる
        (language-learning-audio #149, #220). 言えれば音声レッスン側で閉じ、レッスンの時間はかからない.
        言えなければ新しい失敗になる. 項目ごとに既存の問いを 1 件 (項目の少ないものを優先、同じなら新しい
        レッスンのもの) 選んで open にし、期限を明日に引き寄せる. 閉じた項目の問いは open を外す.
        問いがまだない項目は聞けない (plan が問いを持ってくるので、普通は足りている)."""
        chosen: set[str] = set()
        for item in sorted(open_ids):
            cands = [
                (len(e.items), -e.source_lesson, k)
                for k, e in self.entries.items()
                if item in e.items and not e.bonus
            ]
            if cands:
                chosen.add(min(cands)[2])
        for k, e in self.entries.items():
            if k in chosen:
                self._bring_forward(e, today)
            else:
                e.open = False  # 選ばれなかった問いと、閉じた項目の問いは open を外す (項目ごとに 1 件だけが open)

    @staticmethod
    def _bring_forward(entry: Entry, today: date) -> None:
        """未解決の項目 (音声レッスン側の open_items) を含む問いは、期限を明日に戻す.
        音声レッスン側は「言えた」と確かめられるまで項目を閉じない (language-learning-audio
        #149) ので、``ok`` の間隔 (7日、14日…) を待たせると何週間も開いたままになる.
        結果の履歴 (state・streak) はそのまま、次の確認の日だけ早め、優先度も上げる
        (``open``: 期限前でなくなれば ``failed`` と同じ tier. ``ok`` のままだと上限で最初に外される)."""
        tomorrow = (today + timedelta(days=1)).isoformat()
        if entry.due > tomorrow:
            entry.due = tomorrow
        entry.open = True

    # ---- 読み書き -------------------------------------------------------

    @classmethod
    def load(cls, path: Path, today: date) -> "ReviewQueue":
        """読む. 旧形式 ({"lesson", "questions"}) なら変換して書き直し、元のファイルは
        ``<path>.v1.bak`` に残す. ファイルがない・読めないときは空."""
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError) as e:
            # 次の保存で上書きしないよう、読めないファイルは脇へ退ける
            broken = path.with_name(path.name + ".broken")
            logging.error(f"振り返りキューを読めませんでした ({broken} に退避): {e}")
            path.replace(broken)
            return cls()
        if raw.get("format") == FORMAT:
            reports = {int(n): _report(r) for n, r in raw.get("pending_reports", {}).items()}
            # #127: a gap is valid only for the answer it was measured on: drop any whose item has no outcome waiting in its lesson's report
            gaps = {}
            for n, g in raw.get("pending_gaps", {}).items():
                waiting = {i for ids in reports.get(int(n), empty_report()).values() for i in ids}
                kept = {i: int(v) for i, v in g.items() if i in waiting}
                if kept:
                    gaps[int(n)] = kept
            return cls(
                _rekeyed({k: Entry(**v) for k, v in raw.get("items", {}).items()}),
                reports,
                int(raw.get("refined", 0)),
                gaps,
            )
        queue = cls.from_legacy(raw, today)
        shutil.copyfile(path, path.with_name(path.name + ".v1.bak"))
        queue.save(path)
        return queue

    @classmethod
    def from_legacy(cls, raw: dict, today: date) -> "ReviewQueue":
        """旧形式の問いは未回答 (unseen)、期限は変換した日. 実際に言えたかは
        learner.json からは分からないため."""
        queue = cls()
        for q in raw.get("questions", []):
            items = list(q.get("items") or [])
            if items and key_for(items) not in queue.entries:
                queue.entries[key_for(items)] = Entry(
                    items=items,
                    prompt=q["prompt"],
                    answer=q["answer"],
                    source_lesson=int(raw.get("lesson", 0)),
                    due=today.isoformat(),
                )
        return queue

    def save(self, path: Path) -> None:
        data = {
            "format": FORMAT,
            "items": {k: asdict(e) for k, e in self.entries.items()},
            "pending_reports": {str(n): v for n, v in self.pending_reports.items()},
            "refined": self.refined,
            **({"pending_gaps": {str(n): g for n, g in self.pending_gaps.items()}} if self.pending_gaps else {}),
        }
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, path)


def _report(raw: list[str] | dict[str, list[str]]) -> Report:
    """保存された報告. 以前の形式 (言えなかった項目のリストだけ) も読む."""
    report = empty_report()
    if isinstance(raw, list):
        report["failed"] = list(raw)
    else:
        report.update({k: list(v) for k, v in raw.items() if k in report})
    return report
