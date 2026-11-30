"""language-learning-audio #579 (the owner, 2026-11-30: a hard item is kept coming for as many days as it is chosen «言えなかった» in a row): the
items chosen in the previous lesson's feedback come first in this lesson's «練習が足りなかった・言えなかった表現», marked «前回も選んだ», so the
learner can choose them again at once, even when the select is full."""
import asyncio
import tempfile
import unittest
from pathlib import Path

from src.feedback import FeedbackView, Ledger
from tests.test_more_sooner import plan, record_of


def sooner_select(view):
    return next(c for c in view.children if hasattr(c, "options") and "練習が足りなかった" in (c.placeholder or ""))


class SoonerAgainTests(unittest.TestCase):
    def test_last_lesson_s_choices_come_first_and_marked(self):
        with tempfile.TemporaryDirectory() as td:
            record = record_of(Path(td), plan(60))
            ledger = Ledger(Path(td) / "yuki")
            ledger.append({"lesson": 63, "manifest": "lesson-063", "sooner": ["r05"]})
            ledger.append({"lesson": 64, "manifest": "lesson-064", "sooner": ["r50", "r07"]})  # r50: past the 25 the select holds
            ledger.append({"lesson": 64, "manifest": "lesson-064", "sooner": ["r50", "r40"]})  # sent again: the last one counts
            ledger.append({"lesson": 65, "manifest": "lesson-065", "sooner": ["r01"]})  # this lesson's own: not «previous»
            prev = ledger.previous_sooner(record)
            self.assertEqual(prev, ["r50", "r40"])

            async def run():
                select = sooner_select(FeedbackView(record, 1, lambda a: None, previous_sooner=prev))  # type: ignore[arg-type,return-value]
                values = [o.value for o in select.options]
                self.assertEqual(len(values), 25)
                self.assertEqual(set(values[:2]), {"r40", "r50"}, "first, though the lesson asked them late")
                self.assertTrue(all(o.description.startswith("前回も選んだ") for o in select.options[:2]))
                self.assertEqual(values[2:4], ["nyr1", "nyr2"], "then today's new items, as before")
                self.assertEqual(len(set(values)), 25, "each item once")

            asyncio.run(run())

    def test_new_items_never_crowd_them_out(self):
        """Review of #261: with 24 or 25 new items, the new items took the select's places first, and last lesson's choices fell out."""
        with tempfile.TemporaryDirectory() as td:
            p = plan(40)
            p["new_items"] = [{"id": f"n{k:02d}", "target": f"Nýtt {k}.", "meaning": f"新 {k}"} for k in range(30)]
            record = record_of(Path(td), p)

            async def run():
                select = sooner_select(FeedbackView(record, 1, lambda a: None, previous_sooner=["r30", "r35"]))  # type: ignore[arg-type,return-value]
                values = [o.value for o in select.options]
                self.assertEqual(len(values), 25)
                self.assertEqual(values[:2], ["r30", "r35"])
                self.assertEqual(values[2:], [f"n{k:02d}" for k in range(23)], "the new items fill the rest")

            asyncio.run(run())

    def test_a_new_item_that_gave_its_place_is_offered_in_the_picker(self):
        """Review of #261: with 24 new items and two earlier choices, one new item was in neither the select nor «他の表現を追加»."""
        from tests.test_feedback import interaction

        with tempfile.TemporaryDirectory() as td:
            p = plan(40)
            p["new_items"] = [{"id": f"n{k:02d}", "target": f"Nýtt {k}.", "meaning": f"新 {k}"} for k in range(24)]
            p["exercises"] += [{"index": 100 + k, "kind": "intro", "stage": "intro", "items": [f"n{k:02d}"], "label": "", "start_s": 30.0 + k,
                                "duration_s": 5} for k in range(24)]
            record = record_of(Path(td), p)

            async def run():
                view = FeedbackView(record, 1, lambda a: None, previous_sooner=["r30", "r35"])  # type: ignore[arg-type,return-value]
                select = sooner_select(view)
                values = [o.value for o in select.options]
                self.assertEqual(values[:2], ["r30", "r35"])
                self.assertNotIn("n23", values, "the select is full")
                more = next(c for c in view.children if getattr(c, "label", "") and c.label.startswith("他の表現を追加"))
                log = []
                await more.callback(interaction(log))
                picker = log[-1][2]["view"]
                ids = [i["id"] for i, _ in picker.items]
                self.assertEqual(ids[0], "n23", "the displaced new item, at the time it was introduced (before the reviews asked later)")
                self.assertTrue(picker.select.options[0].description.startswith("新出 "))
                picker.select._values = ["n23"]
                await picker.select.callback(interaction(log))
                await {c.label: c for c in picker.children if getattr(c, "label", "")}["追加"].callback(interaction(log))
                self.assertIn("n23", view.answers.sooner)

            asyncio.run(run())

    def test_with_nothing_chosen_before_the_order_is_as_it_was(self):
        with tempfile.TemporaryDirectory() as td:
            record = record_of(Path(td), plan(30))
            self.assertEqual(Ledger(Path(td) / "yuki").previous_sooner(record), [])

            async def run():
                before = [o.value for o in sooner_select(FeedbackView(record, 1, lambda a: None)).options]  # type: ignore[arg-type,return-value]
                after = [o.value for o in sooner_select(FeedbackView(record, 1, lambda a: None, previous_sooner=[])).options]  # type: ignore[arg-type,return-value]
                self.assertEqual(before, after)
                self.assertEqual(before[:2], ["nyr1", "nyr2"])

            asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
