"""language-learning-audio (the owner, after lesson 80: «自動文法解説がイマイチ»): the LLM's explanations made things up («nágranni minn» in English
word order, «Mér er gaman» as an idiom, a scene no lesson has, case names). They now build on what the course says of each item (plan.json's
``facts``: its literal words, its form's reason, the anchor frame its word is like, its situation) and on the sentence the lesson said, under
rules that forbid case names, invented scenes and generic memory tips, and ask for «ネイティブに確かめて» where a claim is not sure."""
import unittest
from pathlib import Path

from src.feedback import EXPLAIN_SYSTEM, GROUNDING_RULES, SUPPORT_SYSTEM, Answers, Record, explain_messages, facts_lines, support_messages

ITEM = {"id": "get_eg_fengid_reikninginn", "target": "Get ég fengið reikninginn?", "meaning": "Can I have the bill?", "kind": "phrase",
        "facts": {"like": {"reikninginn": "um bankann"}, "situation": "You've finished eating. Ask for the bill."}}
FEEL = {"id": "mer_lidur_illa", "target": "Mér líður illa.", "meaning": "I feel unwell.", "kind": "phrase",
        "facts": {"why": "Some feelings happen to you: the one who feels is «mér», 'to me', not «ég».", "literal": "To me it goes badly."}}
PLAN = {"lesson_number": 80, "new_items": [ITEM, FEEL], "reviewed_items": [], "exercise_items": [ITEM, FEEL],
        "exercises": [{"index": 0, "kind": "recall", "stage": "meaning", "items": ["get_eg_fengid_reikninginn"], "label": "meaning: Get ég fengið reikninginn?"}]}


class ExplainGroundingTests(unittest.TestCase):
    def setUp(self):
        self.record = Record(Path("."), {"lesson": 80}, PLAN)

    def test_the_course_s_facts_go_with_each_item(self):
        self.assertEqual(facts_lines(ITEM), ["教材の情報・同じ形のお手本: «reikninginn» は «um bankann» と同じ形", "教材の情報・場面: You've finished eating. Ask for the bill."])
        self.assertEqual(facts_lines({"id": "x"}), [], "an older plan: nothing")
        user = explain_messages(self.record, Answers(sooner=["get_eg_fengid_reikninginn", "mer_lidur_illa"]))[-1]["content"]
        self.assertIn("教材の情報・同じ形のお手本: «reikninginn» は «um bankann» と同じ形", user)
        self.assertIn("教材の情報・直訳: To me it goes badly.", user)
        self.assertIn("教材の情報・形の理由:", user)
        self.assertIn("レッスンで使った文: Get ég fengið reikninginn?", user)
        grammar = support_messages(self.record, {"item_id": "mer_lidur_illa", "kind": "grammar"})[-1]["content"]
        self.assertIn("教材の情報・形の理由:", grammar)

    def test_both_prompts_carry_the_rules(self):
        for system in (EXPLAIN_SYSTEM, SUPPORT_SYSTEM):
            self.assertIn(GROUNDING_RULES, system)
        for rule in ("教材の情報", "ネイティブに確かめて", "文法用語", "場面は教材の場面", "一般的な覚え方", "語順の比較"):
            self.assertIn(rule, GROUNDING_RULES)


if __name__ == "__main__":
    unittest.main()
