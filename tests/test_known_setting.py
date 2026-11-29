"""language-learning-audio #643: the lessons' instruction language per user (/lesson-configure «案内の言語»). With no setting it is the config's
(LESSON_KNOWN); a choice is passed to generate, refine-review and questions as --known, with the voice profile of that language
(LESSON_PROFILE's «-en.toml» changed to «-ja.toml», when that file exists)."""

import json
import tempfile
import unittest
from pathlib import Path

from src import usersettings
from src.lesson import LessonConfig


def cfg_in(td, known="en", profile="profiles/edge-is-en.toml"):
    lla = Path(td) / "lla"
    (lla / "profiles").mkdir(parents=True)
    for lang in ("en", "ja"):
        (lla / "profiles" / f"edge-is-{lang}.toml").write_text("", "utf-8")
    return LessonConfig(root=Path(td) / "root", users={1: "yuki"}, known=known, profile=profile, lla_dir=lla)


def arg(args, flag):
    return args[args.index(flag) + 1]


class KnownSettingTests(unittest.TestCase):
    def test_no_setting_is_the_config_s_language(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = cfg_in(td)
            self.assertIsNone(cfg.user_settings("yuki").known)
            self.assertEqual(cfg.known_for("yuki"), "en")
            args = cfg.generate_args("yuki")
            self.assertEqual((arg(args, "--known"), arg(args, "--profile")), ("en", "profiles/edge-is-en.toml"))
            self.assertIn("案内の言語: 英語", cfg.user_settings("yuki").describe(cfg.known))

    def test_a_choice_is_kept_and_passed_with_its_voice_profile(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = cfg_in(td)
            settings = cfg.user_settings("yuki")
            settings.known = "ja"
            usersettings.save(cfg.user_dir("yuki"), settings)
            again = cfg.user_settings("yuki")
            self.assertEqual((again.known, cfg.known_for("yuki")), ("ja", "ja"))
            args = cfg.generate_args("yuki", known=again.known)
            self.assertEqual((arg(args, "--known"), arg(args, "--profile")), ("ja", "profiles/edge-is-ja.toml"))
            self.assertIn("案内の言語: 日本語", again.describe(cfg.known))
            (cfg.user_dir("yuki") / usersettings.SETTINGS_FILE).write_text(json.dumps({"known": "fr"}), "utf-8")
            self.assertIsNone(cfg.user_settings("yuki").known, "an unknown value is no choice: the config's")

    def test_a_language_with_no_profile_of_its_own_keeps_the_config_s(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = cfg_in(td)
            (cfg.lla_dir / "profiles" / "edge-is-ja.toml").unlink()
            with self.assertLogs(level="WARNING"):
                self.assertEqual(cfg.profile_for("ja"), "profiles/edge-is-en.toml")
            other = cfg_in(Path(td) / "b", profile="profiles/openai.toml")
            self.assertEqual(other.profile_for("ja"), "profiles/openai.toml", "a profile not named by its language is kept")


if __name__ == "__main__":
    unittest.main()
