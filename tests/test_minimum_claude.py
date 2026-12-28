import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from asm_app import minimum_claude as probe


class ClaudeProbeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.file = self.folder / "SKILL.md"
        self.file.write_text("example")

    def run_probe(self):
        return probe.discover({"repo": self.folder}, {"example": [self.file]})

    @patch.object(probe, "desktop_cli", return_value="claude")
    @patch.object(probe.subprocess, "run")
    def test_initialize_only_and_require_file(self, run, cli):
        roster = [{"name": "example"}, {"name": "help", "builtin": True}]
        reply = dict(type="control_response", response=dict(
            request_id="skill_probe", subtype="success", response=dict(commands=roster)))
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps(reply))
        self.assertTrue(self.run_probe()["ready"])
        args = run.call_args.args[0]
        self.assertIn("--strict-mcp-config", args)
        self.assertIn("--no-session-persistence", args)
        message = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(message["type"], "control_request")
        self.assertEqual(message["request"]["subtype"], "initialize")
        self.file.unlink()
        self.assertEqual(self.run_probe()["locations"]["repo"]["conflicting"], ["example"])

    @patch.object(probe, "desktop_cli", return_value="claude")
    @patch.object(probe.subprocess, "run")
    def test_builtin_and_invalid_answers_fail_closed(self, run, cli):
        reply = dict(type="control_response", response=dict(
            request_id="skill_probe", subtype="success",
            response=dict(commands=[{"name": "example", "builtin": True}])))
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps(reply))
        self.assertEqual(self.run_probe()["locations"]["repo"]["missing"], ["example"])
        for text in ("invalid", "{}", ""):
            run.return_value = subprocess.CompletedProcess([], 0, text)
            self.assertFalse(self.run_probe()["ready"])

    def test_no_installation(self):
        with patch.object(probe, "desktop_cli", side_effect=FileNotFoundError):
            result = self.run_probe()
            self.assertFalse(result["ready"])
            self.assertTrue(result["problems"])
