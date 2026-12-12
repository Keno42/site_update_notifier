"""src/listening.py と、振り返りの聞き取りカード (language-learning-audio #672) のテスト. 実行: python -m unittest discover -s tests -t ."""

import asyncio
import contextlib
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from src.cards import CardQueue
from src.lesson import LessonConfig, Lessons
from src.listening import parse_listen, pick, read_log, record_tap, render, weekly_line
from src.review import ReviewSession, ReviewView
from src.review_queue import ReviewQueue
from tests.test_scenes import QUESTIONS, RESPOND, FakeInteraction

D = date(2026, 12, 12)
CARD = {
    "id": "listen:cafe:1:1:1", "theme": "cafe", "level": 1, "turn": 1, "say": "Hvað get ég gert fyrir þig?",
    "meaning": "何にしましょう？", "choices": ["袋はいりますか？", "何にしましょう？", "レシートはいりますか？", "ごゆっくり！"],
    "answer": 1, "unknown_words": ["gert"],
}  # fmt: skip


def listen_card(**kw):
    return parse_listen(json.dumps([dict(CARD, **kw)]))[0]


def session_with(td, scenes):
    path = Path(td) / "pending_review.json"
    queue = ReviewQueue.load(path, D)
    queue.add_from_plan({"lesson_number": 1, "new_items": [], "review": QUESTIONS}, D)
    return ReviewSession(
        queue, queue.select(D, 10), path, D, [], CardQueue(), Path(td) / "reading_queue.json", scenes=list(scenes),
        scene_queue=CardQueue(), scene_path=Path(td) / "scene_queue.json", listen_path=Path(td) / "listen_log.jsonl",
    )  # fmt: skip


class ParsePickTests(unittest.TestCase):
    def test_parse_keeps_only_cards_with_four_choices_and_an_answer(self):
        out = json.dumps([CARD, dict(CARD, id="x", choices=["a", "b"]), dict(CARD, id="y", answer=4), {"say": "no id"}])
        self.assertEqual([c["id"] for c in parse_listen(out)], [CARD["id"]])
        self.assertEqual(parse_listen(out)[0]["kind"], "listen")

    def test_a_card_asked_once_is_never_asked_again_and_the_least_asked_theme_comes_first(self):
        deck = [dict(CARD, id="a", theme="cafe"), dict(CARD, id="b", theme="cafe"), dict(CARD, id="c", theme="hotel")]
        self.assertEqual(pick(deck, [])["id"], "a")
        self.assertEqual(pick(deck, [{"id": "a", "theme": "cafe"}])["id"], "c", "the theme asked least first")
        self.assertIsNone(pick(deck, [{"id": i, "theme": "x"} for i in "abc"]))


class RenderTests(unittest.TestCase):
    def test_heard_before_the_tap_and_read_after(self):
        card = listen_card()
        before = render(card, 1, 2, None, speak=True)
        self.assertIn("**場面 1/2**（聞き取り）", before)
        self.assertNotIn(card["say"], before, "heard, not read, before the tap")
        self.assertIn("2. 何にしましょう？", before)
        self.assertIn("✅ 正解（2）", render(card, 1, 2, 1, speak=True))
        wrong = render(card, 1, 2, 0, speak=True)
        self.assertIn("❌ 選んだのは 1、正解は 2", wrong)
        self.assertIn(f"相手: «{card['say']}» — 何にしましょう？", wrong)

    def test_without_speech_the_line_is_shown(self):
        self.assertIn(f"相手: «{CARD['say']}»", render(listen_card(), 1, 1, None, speak=False))


class WeeklyTests(unittest.TestCase):
    def test_the_rate_of_the_past_week_by_theme(self):
        log = [
            {"date": (D - timedelta(days=1)).isoformat(), "theme": "cafe", "right": True},
            {"date": (D - timedelta(days=2)).isoformat(), "theme": "cafe", "right": False},
            {"date": (D - timedelta(days=3)).isoformat(), "theme": "hotel", "right": True},
            {"date": (D - timedelta(days=9)).isoformat(), "theme": "hotel", "right": False},
        ]
        self.assertEqual(weekly_line(log, D), "👂 **聞き取りカード**（過去7日）: 最初のタップで正解 2/3（cafe 1/2・hotel 1/1）")
        self.assertEqual(weekly_line([], D), "")

    def test_a_tap_made_by_reading_is_not_counted(self):
        log = [
            {"date": (D - timedelta(days=1)).isoformat(), "theme": "cafe", "right": False, "heard": True},
            {"date": (D - timedelta(days=1)).isoformat(), "theme": "cafe", "right": True, "heard": False},
        ]
        self.assertEqual(weekly_line(log, D), "👂 **聞き取りカード**（過去7日）: 最初のタップで正解 0/1（cafe 0/1）")
        self.assertEqual(weekly_line(log[1:], D), "", "read, not heard: no listening score")

    def tap_with_speech(self, press: bool, fails: bool = False) -> list[dict]:
        async def scenario(td):
            s = session_with(td, [listen_card()])

            async def noop(*_):
                pass

            @contextlib.asynccontextmanager
            async def speak(card):
                if fails:
                    raise RuntimeError("no voice")
                mp3 = Path(td) / "x.mp3"
                mp3.write_bytes(b"ID3")
                yield mp3

            view = ReviewView(s, 1, noop, noop, speak=speak)
            for _ in QUESTIONS:
                await {b.label: b for b in view.children}["答えを見る"].callback(FakeInteraction())
                await {b.label: b for b in view.children}["言えた"].callback(FakeInteraction())
            if press:
                await {b.label: b for b in view.children}["🔊"].callback(FakeInteraction())
            await {b.label: b for b in view.children}["2"].callback(FakeInteraction())
            return read_log(s.listen_path)

        with tempfile.TemporaryDirectory() as td:
            return asyncio.run(scenario(td))

    def test_a_tap_counts_as_listening_only_after_the_audio_reached_the_learner(self):
        self.assertEqual([r["heard"] for r in self.tap_with_speech(press=True)], [True])
        self.assertEqual([r["heard"] for r in self.tap_with_speech(press=False)], [False], "🔊 never pressed: a guess or a read")
        failed = self.tap_with_speech(press=True, fails=True)
        self.assertEqual([r["heard"] for r in failed], [False], "the audio could not be made")
        self.assertEqual(weekly_line(failed, D), "")

    def test_without_speech_the_tap_is_marked_as_read(self):
        async def scenario(td):
            s = session_with(td, [listen_card()])

            async def noop(*_):
                pass

            view = ReviewView(s, 1, noop, noop, speak=None)
            for _ in QUESTIONS:
                await {b.label: b for b in view.children}["答えを見る"].callback(FakeInteraction())
                await {b.label: b for b in view.children}["言えた"].callback(FakeInteraction())
            await {b.label: b for b in view.children}["2"].callback(FakeInteraction())
            return read_log(s.listen_path)

        with tempfile.TemporaryDirectory() as td:
            logged = asyncio.run(scenario(td))
        self.assertEqual([(r["right"], r["heard"]) for r in logged], [(True, False)])
        self.assertEqual(weekly_line(logged, D), "")


class SessionTests(unittest.TestCase):
    def test_the_first_tap_is_kept_before_the_answer_and_the_card_has_no_schedule(self):
        async def scenario(td):
            s = session_with(td, [RESPOND, listen_card()])

            async def noop(*_):
                pass

            @contextlib.asynccontextmanager
            async def speak(card):
                mp3 = Path(td) / "x.mp3"
                mp3.write_bytes(b"ID3")
                spoken.append(card["text"])
                yield mp3

            spoken: list[str] = []
            view = ReviewView(s, 1, noop, noop, speak=speak)

            def labels():
                return {b.label: b for b in view.children}

            for _ in QUESTIONS:
                await labels()["答えを見る"].callback(FakeInteraction())
                await labels()["言えた"].callback(FakeInteraction())
            await labels()["答えを見る"].callback(FakeInteraction())
            await labels()["言えた"].callback(FakeInteraction())  # the scene card
            before = sorted(labels())
            await labels()["🔊"].callback(FakeInteraction())
            await labels()["1"].callback(FakeInteraction())  # a wrong first tap
            logged = read_log(s.listen_path)
            after = sorted(labels())
            await labels()["次へ"].callback(FakeInteraction())
            return s, before, after, logged, spoken

        with tempfile.TemporaryDirectory() as td:
            s, before, after, logged, spoken = asyncio.run(scenario(td))
            self.assertEqual(before, ["1", "2", "3", "4", "🔊"])
            self.assertEqual(after, ["次へ", "🔊"])
            self.assertEqual(spoken, [CARD["say"]])
            self.assertEqual([(r["id"], r["chosen"], r["right"], r["unknown_words"]) for r in logged], [(CARD["id"], 0, False, 1)])
            self.assertEqual((logged[0]["choices"], logged[0]["answer"]), (CARD["choices"], 1), "the choices shown are kept with the tap")
            self.assertTrue(s.done)
            self.assertEqual(s.scene_results[-1], "failed")
            self.assertNotIn(CARD["id"], CardQueue.load(s.scene_path).cards, "no schedule of its own: asked once")

    def test_a_second_tap_changes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            s = session_with(td, [listen_card()])
            for _ in QUESTIONS:
                s.rate("ok")
            s.tap(1)
            s.tap(0)
            self.assertEqual(s.tapped, 1)
            self.assertEqual(len(read_log(s.listen_path)), 1)


class PickScenesTests(unittest.TestCase):
    def test_a_listening_card_takes_one_of_the_scene_slots(self):
        async def scenario(td, listen_deck):
            cfg = LessonConfig(root=Path(td), users={1: "yuki"}, review_limit=20, scene_cards=3, reading_cards=0)
            cfg.user_dir("yuki").mkdir(exist_ok=True)
            lessons = Lessons(cfg)

            async def scene_deck(name, channel=None, learner=True):
                return [dict(RESPOND, id=f"s{i}") for i in range(5)]

            async def deck(name, channel=None):
                return listen_deck

            lessons.scene_deck = scene_deck
            lessons.listen_deck = deck
            _, picked = await lessons.pick_scenes("yuki", ReviewQueue(), D)
            return [c["id"] for c in picked]

        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(asyncio.run(scenario(td, [listen_card()])), ["s0", "s1", CARD["id"]])
            record_tap(Path(td) / "yuki" / "listen_log.jsonl", listen_card(), 1, D)
            self.assertEqual(asyncio.run(scenario(td, [listen_card()])), ["s0", "s1", "s2"], "asked once: the slot goes back to a scene card")
            self.assertEqual(asyncio.run(scenario(td, [])), ["s0", "s1", "s2"])


if __name__ == "__main__":
    unittest.main()
