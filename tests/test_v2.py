import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import default_config, migrate_config
from grammar import build_grammar, grammar_signature, wake_word_phrases
from commands import match_command_detailed, normalize_text
from listener import wake_word_in_text


class V2Tests(unittest.TestCase):
    def test_config_migration_from_v1(self):
        old = {
            "wake_word": "Jarvis",
            "wake_word_enabled": True,
            "engine": "vosk",
            "commands": [
                {"label": "Shutdown PC", "action": "shutdown", "phrases": ["shutdown my pc"]}
            ],
        }
        cfg = migrate_config(old)
        self.assertEqual(cfg["version"], 3)
        self.assertEqual(cfg["wake_word"], "Jarvis")
        self.assertTrue(cfg["grammar_enabled"])
        self.assertEqual(cfg["commands"][0]["action"], "shutdown")
        self.assertTrue(cfg["commands"][0]["enabled"])
        self.assertIn("noise_gate_enabled", cfg)

    def test_grammar_standby_and_command(self):
        cfg = default_config()
        g1 = build_grammar(cfg, "standby")
        g2 = build_grammar(cfg, "command")
        phrases1 = json.loads(g1)
        phrases2 = json.loads(g2)
        self.assertIsInstance(phrases1, list)
        self.assertTrue(any("it is me" in p for p in phrases1))
        self.assertTrue(any("its me" in p for p in phrases1))
        self.assertTrue(any("shutdown my pc" in p for p in phrases1))
        self.assertGreater(len(phrases2), len(phrases1))
        cfg["grammar_enabled"] = False
        self.assertIsNone(build_grammar(cfg))

    def test_wake_word_variants(self):
        v = wake_word_phrases("it's me", ["jarvis"])
        self.assertIn("it's me", v)
        self.assertIn("it is me", v)
        self.assertIn("hey jarvis", v)

    def test_wake_detection(self):
        ok, rem = wake_word_in_text("Jarvis, open notepad", "it's me", ["jarvis"])
        self.assertTrue(ok)
        self.assertEqual(rem, "open notepad")
        ok, rem = wake_word_in_text("it's me shutdown my pc", "it's me", [])
        self.assertTrue(ok)
        self.assertEqual(rem, "shutdown my pc")

    def test_grammar_hot_reload_signature(self):
        cfg = default_config()
        sig = grammar_signature(cfg)
        self.assertEqual(sig, grammar_signature(dict(cfg)))
        cfg["wake_word_aliases"] = ["jarvis"]
        self.assertNotEqual(sig, grammar_signature(cfg))
        sig2 = grammar_signature(cfg)
        cfg["commands"][0]["phrases"].append("power down pc")
        self.assertNotEqual(sig2, grammar_signature(cfg))
        self.assertIn("power down pc", json.loads(build_grammar(cfg, "command")))

    def test_matcher_v2(self):
        cmds = default_config()["commands"]
        for phrase in ("shut down the computer", "shut down compute", "turn off my pc", "shutdown my pc"):
            m = match_command_detailed(phrase, cmds)
            self.assertIsNotNone(m, phrase)
            self.assertEqual(m.command["action"], "shutdown", phrase)
        m = match_command_detailed("lock my pc", cmds)
        self.assertEqual(m.command["action"], "lock")
        self.assertEqual(normalize_text("It's me, Shutdown My PC!"), "it s me shutdown my pc")


if __name__ == "__main__":
    unittest.main()
