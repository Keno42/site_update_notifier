"""language-learning-audio #666 (the owner's choice of 2026-12-03): an instruction in Icelandic is to be understood when heard, never said. The
written review asks what it means: the card plays its line (``listen``), hides the line's text before the answer when it can be played (as a
scene card hides its partner's words, #176 review), and shows it with the answer. A question queued before, which asks the learner to say the
instruction, is converted: one of one item by ``audiolesson questions`` (``refresh_wording``), one with its part by the queue's one refinement
(``REFINE_VERSION``), and any by the next plan that asks it."""
import asyncio
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from src.review import LISTEN_HINT, ReviewSession, ReviewView
from src.review_queue import REFINE_VERSION, Entry, ReviewQueue, key_for

D = date(2026, 12, 4)
PROMPT = "What does this instruction mean?\nEndurtaktu."
MEANING = {"items": ["endurtaktu"], "prompt": PROMPT, "answer": "Repeat", "listen": "Endurtaktu.", "also": [], "literal": ""}
TAKK = {"items": ["takk"], "prompt": "Thank someone.", "answer": "Takk."}
# the question a lesson before #666 queued: say the instruction from its meaning
SAY = Entry(items=["endurtaktu"], prompt='How do you say: the instruction "Repeat"', answer="Endurtaktu.", source_lesson=74, due=D.isoformat())
FRESH = {"endurtaktu": {"prompt": PROMPT, "answer": "Repeat", "cues": [PROMPT], "also": [], "literal": "", "listen": "Endurtaktu."}}


class FakeInteraction:
    def __init__(self):
        self.user = SimpleNamespace(id=1)
        self.followups = []
        it = self

        class Response:
            async def edit_message(self, content=None, view="unchanged"):
                pass

            async def defer(self, ephemeral=False, thinking=False):
                pass

        class Followup:
            async def send(self, content=None, file=None, ephemeral=False):
                it.followups.append((content, ephemeral))
                if file:
                    file.close()

        self.response = Response()
        self.followup = Followup()


class ListenCardTests(unittest.TestCase):
    def test_kept_and_heard_before_the_answer_read_with_it(self):
        with tempfile.TemporaryDirectory() as td:
            queue = ReviewQueue()
            queue.add_from_plan({"lesson_number": 76, "new_items": [{"id": "endurtaktu"}], "review": [MEANING, TAKK]}, D)
            path = Path(td) / "q.json"
            queue.save(path)
            back = ReviewQueue.load(path, D)
            self.assertEqual((back.entries["endurtaktu"].listen, back.entries["takk"].listen), ("Endurtaktu.", ""))
            session = ReviewSession(back, ["endurtaktu"], path, D)
            before = session.render(revealed=False, speak=True)
            self.assertIn("What does this instruction mean?\n" + LISTEN_HINT, before)
            self.assertNotIn("Endurtaktu", before, "heard, not read, before the answer")
            after = session.render(revealed=True, speak=True)
            self.assertIn(PROMPT, after, "the line with the answer")
            self.assertIn("答え: **Repeat**", after)
            unspoken = session.render(revealed=False, speak=False)
            self.assertIn(PROMPT, unspoken, "nothing to play it with: the line is read")
            self.assertNotIn(LISTEN_HINT, unspoken)

    def test_the_speaker_plays_the_line_before_and_after_the_answer(self):
        async def scenario(td):
            spoken = []

            @contextlib.asynccontextmanager
            async def speak(card):
                spoken.append(card["text"])
                mp3 = Path(td) / "x.mp3"
                mp3.write_bytes(b"ID3")
                yield mp3

            async def noop(*_):
                pass

            queue = ReviewQueue()
            queue.add_from_plan({"lesson_number": 76, "new_items": [], "review": [MEANING, TAKK]}, D)
            s = ReviewSession(queue, ["endurtaktu", "takk"], Path(td) / "q.json", D)
            view = ReviewView(s, 1, noop, noop, speak=speak)

            def labels():
                return {b.label: b for b in view.children}

            seen = [sorted(labels())]
            before, after = FakeInteraction(), FakeInteraction()
            await labels()["🔊"].callback(before)
            await labels()["答えを見る"].callback(FakeInteraction())
            seen.append(sorted(labels()))
            await labels()["🔊"].callback(after)
            await labels()["言えた"].callback(FakeInteraction())
            seen.append(sorted(labels()))
            return seen, spoken, before.followups, after.followups

        with tempfile.TemporaryDirectory() as td:
            seen, spoken, before, after = asyncio.run(scenario(td))
        self.assertIn("🔊", seen[0], "heard before answering")
        self.assertIn("🔊", seen[1], "and with the answer")
        self.assertNotIn("🔊", seen[2], "no 🔊 on a question with nothing to hear")
        self.assertEqual(spoken, ["Endurtaktu.", "Endurtaktu."])
        # before the answer the reply names the card, not the line, which the card hides for listening (as a scene card's partner, #176 review)
        self.assertEqual(before, [("🔊 振り返り 1/2（指示の音声）", True)])
        self.assertEqual(after, [("🔊 振り返り 1/2「Endurtaktu.」", True)])


class ConversionTests(unittest.TestCase):
    def test_a_queued_say_question_becomes_the_meaning_question_and_keeps_its_schedule(self):
        q = ReviewQueue()
        q.entries["endurtaktu"] = replace(SAY, state="failed", open=True, reviews=2)
        self.assertEqual(q.refresh_wording(FRESH), 1)
        e = q.entries["endurtaktu"]
        self.assertEqual((e.prompt, e.answer, e.listen, e.also, e.literal), (PROMPT, "Repeat", "Endurtaktu.", [], ""))
        self.assertEqual((e.due, e.state, e.open, e.reviews, e.source_lesson), (D.isoformat(), "failed", True, 2, 74), "its schedule and result stay")
        self.assertEqual(q.refresh_wording(FRESH), 0, "once")

    def test_an_older_lla_and_other_questions_keep_the_rules_before(self):
        old = ReviewQueue()
        old.entries["endurtaktu"] = replace(SAY)
        self.assertEqual(old.refresh_wording({"endurtaktu": {k: v for k, v in FRESH["endurtaktu"].items() if k != "listen"}}), 0,
                         "an LLA before #666 says nothing of listen: the card stays")
        q = ReviewQueue()
        q.entries["takk"] = Entry(items=["takk"], prompt="Thank the driver.", answer="Takk fyrir.", source_lesson=70, due=D.isoformat())
        self.assertEqual(q.refresh_wording({"takk": {"prompt": "Thank someone.", "answer": "Takk.", "cues": ["Thank someone."], "listen": ""}}), 0,
                         "a sentence question keyed by one item keeps the plan's wording (§9, #73)")

    def test_a_question_with_its_part_is_converted_by_the_queue_s_refinement(self):
        """Lesson 75's queue holds «Segðu hverja setningu.» asked with «Segðu.», its part: no single item, so only the refinement reaches it."""
        items = ["segdu_hverja_setningu_command", "segdu_command"]
        q = ReviewQueue()
        q.entries[key_for(items)] = Entry(items=items, prompt='How do you say: the instruction "Say each sentence"', answer="Segðu hverja setningu.",
                                          source_lesson=75, due=D.isoformat())
        now = {"items": items, "prompt": "What does this instruction mean?\nSegðu hverja setningu.", "answer": "Say each sentence",
               "listen": "Segðu hverja setningu.", "also": [], "literal": ""}
        self.assertEqual(q.apply_refinement([now], [], D, rewrite=True), 1)
        e = q.entries[key_for(items)]
        self.assertEqual((e.prompt, e.answer, e.listen), (now["prompt"], now["answer"], now["listen"]))
        self.assertEqual(q.apply_refinement([now], [], D, rewrite=True), 0)
        self.assertGreaterEqual(REFINE_VERSION, 7, "a queue refined before #666 is refined once more")

    def test_the_plan_s_question_replaces_the_queued_one(self):
        q = ReviewQueue()
        q.entries["endurtaktu"] = replace(SAY, open=True)
        q.add_from_plan({"lesson_number": 76, "new_items": [], "open_not_fitted": ["endurtaktu"], "review": [MEANING]}, D)
        e = q.entries["endurtaktu"]
        self.assertEqual((e.prompt, e.answer, e.listen), (PROMPT, "Repeat", "Endurtaktu."))
        self.assertTrue(e.open, "a failed instruction is asked again by the review")


LLA = Path(os.environ.get("LLA_ROOT") or Path(__file__).resolve().parent.parent / "external" / "language-learning-audio")


class WithLlaTests(unittest.TestCase):
    """The conversion read from language-learning-audio's own output, as the bot reads it (``questions``; ``refine-review`` with the learner file)."""

    def setUp(self):
        wording = LLA / "audiolesson" / "review_wording.py"
        if not wording.is_file() or "def instruction_question" not in wording.read_text("utf-8"):
            self.skipTest("no language-learning-audio with #666's meaning question here (external/ or LLA_ROOT)")

    def cli(self, *args, stdin=None):
        run = subprocess.run([sys.executable, "-m", "audiolesson.cli", *args], cwd=LLA, input=stdin, capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_questions_converts_a_queued_say_question(self):
        q = ReviewQueue()
        q.entries["endurtaktu"] = replace(SAY)
        self.assertEqual(q.refresh_wording(self.cli("questions", "curricula/is-en", "--known", "en", "--ids", "endurtaktu")), 1)
        e = q.entries["endurtaktu"]
        self.assertEqual((e.prompt, e.answer, e.listen), (PROMPT, "Repeat", "Endurtaktu."))

    def test_refine_review_converts_a_question_with_its_part(self):
        items = ["segdu_hverja_setningu_command", "segdu_command"]
        say = {"items": items, "prompt": 'How do you say: the instruction "Say each sentence"', "answer": "Segðu hverja setningu."}
        with tempfile.TemporaryDirectory() as td:
            out = self.cli("refine-review", "curricula/is-en", "--known", "en", "-l", str(Path(td) / "none.json"),
                           stdin=json.dumps({"review": [say]}, ensure_ascii=False))
        q = ReviewQueue()
        q.entries[key_for(items)] = Entry(items=items, prompt=say["prompt"], answer=say["answer"], source_lesson=75, due=D.isoformat())
        q.apply_refinement(out["review"], out["refined"], D, rewrite=True)
        e = q.entries[key_for(items)]
        self.assertEqual((e.prompt, e.answer, e.listen),
                         ("What does this instruction mean?\nSegðu hverja setningu.", "Say each sentence", "Segðu hverja setningu."))


if __name__ == "__main__":
    unittest.main()
