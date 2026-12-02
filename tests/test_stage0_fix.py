"""Tests for sending a rejected Stage 0 translation back to the model. No real API calls."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from src.translation import translation

FILES = ["Star_Macros.sas", "0 - Standardize.sas", "1 - Group scores.sas"]
BAD = "globals()['measure_average_stddev_2025Jul'] = all_data.describe()\n"
GOOD = "measure_average_stddev_2025Jul = all_data.describe()\n"


class ScriptedChat:
    """Replies to Stage 0 (and its fix requests) from a script; GOOD code for everything else."""

    def __init__(self, stage0_replies):
        self.stage0_replies = list(stage0_replies)
        self.messages = []

    def send_message(self, message):
        self.messages.append(message)
        stage0 = "File: 0 - Standardize.sas" in message or "was rejected" in message
        text = self.stage0_replies.pop(0) if stage0 else GOOD
        return SimpleNamespace(text=text, usage_metadata=None)


class Stage0FixTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.sas_dir, self.out_dir = root / "sas", root / "out"
        self.sas_dir.mkdir()
        for name in FILES:
            (self.sas_dir / name).write_text("data a; set b; run;")

    def run_translator(self, chat):
        client = SimpleNamespace(chats=SimpleNamespace(create=lambda **_: chat))
        with mock.patch.object(translation.genai, "Client", return_value=client), \
             mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):
            translation.translate_sas_files(self.sas_dir, self.out_dir)

    def test_rejected_stage0_is_sent_back_and_fixed(self):
        chat = ScriptedChat([BAD, GOOD])
        self.run_translator(chat)
        fix_requests = [m for m in chat.messages if "was rejected" in m]
        self.assertEqual(len(fix_requests), 1)
        self.assertIn("uses globals()", fix_requests[0])
        stage0 = (self.out_dir / "0 - Standardize.py").read_text()
        self.assertIn(GOOD.strip(), stage0)
        self.assertNotIn(BAD.strip(), stage0)  # (the translator's own loader header uses globals())
        self.assertTrue((self.out_dir / "1 - Group scores.py").exists())  # the run carried on

    def test_gives_up_after_max_fixes(self):
        chat = ScriptedChat([BAD] * (translation.MAX_STAGE0_FIXES + 1))
        with self.assertRaisesRegex(ValueError, "uses globals"):
            self.run_translator(chat)
        self.assertEqual(sum("was rejected" in m for m in chat.messages), translation.MAX_STAGE0_FIXES)


if __name__ == "__main__":
    unittest.main()
