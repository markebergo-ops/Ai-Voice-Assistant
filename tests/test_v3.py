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

    def _match(self, cmd):
        from commands import MatchResult
        return MatchResult(command=cmd, score=0.65, tier="fuzzy", phrase="shut down the computer")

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


if __name__ == "__main__":
    unittest.main()
