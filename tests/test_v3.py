import queue
import sys
import os
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import default_config
from listener import VoiceListener


class ListenerConfirmTests(unittest.TestCase):
    def setUp(self):
        self.q = queue.Queue()
        self.cfg = default_config()
        self.listener = VoiceListener(self.cfg, self.q, lambda: self.cfg)

    def _drain(self):
        out = []
        while True:
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                break
        return out

    def _match(self, cmd, score=0.65, tier="fuzzy"):
        from commands import MatchResult
        return MatchResult(command=cmd, score=score, tier=tier, phrase="shut down the computer")

    def test_spoken_yes_executes_once_without_reconfirming(self):
        shutdown = next(c for c in self.cfg["commands"] if c["action"] == "shutdown")
        self.listener._confirm_pending = {
            "cmd": shutdown, "heard": "shut down computer",
            "match": self._match(shutdown), "deadline": 1e12,
        }
        self.listener.resolve_confirmation(True)
        events = self._drain()
        commands = [e for e in events if e[0] == "command"]
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][2]["action"], "shutdown")
        self.assertIsNone(self.listener._confirm_pending)

    def test_spoken_no_cancels_confirmation(self):
        shutdown = next(c for c in self.cfg["commands"] if c["action"] == "shutdown")
        self.listener._confirm_pending = {
            "cmd": shutdown, "heard": "shut down computer",
            "match": self._match(shutdown), "deadline": 1e12,
        }
        self.listener.resolve_confirmation(False)
        events = self._drain()
        self.assertFalse(any(e[0] == "command" for e in events))
        self.assertIsNone(self.listener._confirm_pending)

    def test_explicit_confirm_safety_requires_confirmation(self):
        cmd = {"label": "Open secret", "action": "open_url", "enabled": True,
               "safety": "confirm", "phrases": ["open secret"], "params": {"url": "https://example.com"}}
        self.listener._commit_command("open secret", cmd, self._match(cmd, score=1.0, tier="exact"), self.cfg)
        events = self._drain()
        self.assertFalse(any(e[0] == "command" for e in events))
        confirms = [e for e in events if e[0] == "confirm"]
        self.assertEqual(len(confirms), 1)
        self.assertIsNotNone(self.listener._confirm_pending)

    def test_abort_command_clears_pending_confirmation(self):
        shutdown = next(c for c in self.cfg["commands"] if c["action"] == "shutdown")
        self.listener._confirm_pending = {
            "cmd": shutdown, "heard": "shut down computer",
            "match": self._match(shutdown), "deadline": 1e12,
        }
        abort_cmd = {"label": "Abort Shutdown", "action": "abort_shutdown", "enabled": True, "safety": "none", "phrases": []}
        self.listener._commit_command("cancel shutdown", abort_cmd, self._match(abort_cmd, score=1.0, tier="exact"), self.cfg, skip_confirm=True)
        self.assertIsNone(self.listener._confirm_pending)


class WorkshopTakeTests(unittest.TestCase):
    def test_take_similarity_and_conflicts(self):
        from commands import find_phrase_conflicts, phrase_similarity
        from config import default_config
        cfg = default_config()
        self.assertGreater(phrase_similarity("open notepad", "open note pad"), 0.8)
        self.assertLess(phrase_similarity("open notepad", "shutdown my pc"), 0.4)
        new_cmd = {"label": "Custom", "action": "open_app", "phrases": ["shutdown my pc", "restart my pc"]}
        conflicts = find_phrase_conflicts(new_cmd, cfg["commands"])
        self.assertTrue(any("Shutdown PC" in c for c in conflicts))
        self.assertTrue(any("Restart PC" in c for c in conflicts))
        # editing index excludes self
        self.assertEqual(find_phrase_conflicts(cfg["commands"][0], cfg["commands"], editing_index=0), [])


    def test_macro_sequence_preview_and_variables(self):
        from commands import expand_params, parse_sequence_steps, preview_sequence
        steps = 'open_app|{"path": "{desktop}\\\\report-{date}.txt"}\nwait|{"seconds": 2}\n{clipboard}'
        parsed = parse_sequence_steps(steps)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[1][0], "wait")
        lines = preview_sequence(steps)
        self.assertIn("Step 1: open_app", lines[0])
        self.assertIn("Step 3:", lines[2])
        expanded = expand_params({"path": "{desktop}/{date}", "note": "{user}"})
        self.assertIn("Desktop", expanded["path"])
        self.assertTrue(expanded["note"])


class PhraseBankTests(unittest.TestCase):
    def test_adaptive_confidence_scales_by_length_and_mode(self):
        cfg = default_config()
        short = VoiceListener._effective_min_conf(cfg, "it's me", "standby")
        phrase = VoiceListener._effective_min_conf(cfg, "shutdown my computer now please", "command")
        self.assertGreater(short, phrase)
        self.assertGreater(short, 14.6)  # noise hallucination score rejected
        self.assertLessEqual(short, 60.0)

    def test_phrase_bank_positive_and_negative(self):
        from tests.phrase_bank.run import check_matcher, load_bank
        cfg = default_config()
        res = check_matcher(cfg, load_bank())
        self.assertEqual(res["positive_ok"], res["positive"])
        self.assertEqual(res["false_positives"], [])
        self.assertTrue(res["gate_ok"])


if __name__ == "__main__":
    unittest.main()
