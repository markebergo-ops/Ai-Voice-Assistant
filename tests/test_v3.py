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


if __name__ == "__main__":
    unittest.main()
