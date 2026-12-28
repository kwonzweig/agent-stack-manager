import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from asm_app import minimum_probe as probe


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.file = self.root / "example" / "SKILL.md"
        self.file.parent.mkdir()
        self.file.write_text("example")
        self.locations = {"home": self.root, "cwd": self.root / "example"}
        self.expected = {"example": [self.file]}
        self.skill = dict(name="suite:example", path=str(self.file), enabled=True, scope="user")

    def check(self, skills, **extra):
        rows = [dict(cwd=str(p), skills=skills, **extra) for p in self.locations.values()]
        with patch.object(probe, "_list_skills", return_value=rows):
            return probe.discover("codex", self.locations, self.expected)

    def test_namespaced_skill_and_unrelated_copy_are_distinct(self):
        result = self.check([self.skill, dict(self.skill, name="example", path=str(self.root / "old"))])
        self.assertTrue(result["ready"])
        self.assertEqual(result["locations"]["cwd"]["matched"], 1)
        self.assertEqual(result["evidence"], "fresh-process")
        json.dumps(result)

    def test_duplicate_full_name_and_unverified_path_block_discovery(self):
        other = dict(self.skill, path=str(self.root / "other" / "SKILL.md"))
        for entries in ([other], [self.skill, other], [dict(self.skill, scope="repo")]):
            with self.subTest(entries=entries):
                result = self.check(entries)
                self.assertFalse(result["ready"])
                self.assertEqual(result["locations"]["cwd"]["conflicting"], ["example"])

    def test_inactive_and_incomplete_results_do_not_pass(self):
        for skills in ([], [dict(self.skill, enabled=False)], [dict(self.skill, enabled=None)]):
            report = self.check(skills)
            self.assertFalse(report["ready"])
            self.assertEqual(report["locations"]["home"]["missing"], ["example"])
        self.assertFalse(self.check([self.skill], errors=[{"message": "bad entry"}])["ready"])
        self.file.unlink()
        self.assertFalse(self.check([self.skill])["ready"])

    def test_no_inference_from_missing_locations_or_unsupported_client(self):
        with patch.object(probe, "_list_skills", return_value=[]) as proc:
            report = probe.discover("claude", self.locations, self.expected)
            proc.assert_not_called()
            self.assertFalse(report["ready"])
            self.assertIn("session", report["problems"][0])
            self.assertFalse(probe.discover("codex", self.locations, self.expected)["ready"])
            self.assertFalse(probe.discover("codex", {}, self.expected)["ready"])

    def test_stdio_reloads_each_directory_and_ignores_notifications(self):
        program = """
import json, sys
init = json.loads(input())
assert init['method'] == 'initialize'
print(json.dumps({'id': init['id'], 'result': {}}), flush=True)
assert json.loads(input())['method'] == 'initialized'
request = json.loads(input())
assert request['method'] == 'skills/list' and request['params']['forceReload']
assert len(request['params']['cwds']) == 2
rows = [dict(cwd=cwd, skills=[SKILL]) for cwd in request['params']['cwds']]
print(json.dumps({'method': 'notice'}))
print(json.dumps({'id': request['id'], 'result': {'data': rows}}), flush=True)
sys.stdin.read()
""".replace("SKILL", repr(self.skill))
        with patch.object(probe, "_COMMAND", [sys.executable, "-c", program]):
            result = probe.discover("codex", {**self.locations, "alias": self.root}, self.expected)
        self.assertTrue(result["ready"], result)
        self.assertEqual(len(result["locations"]), 3)

    def test_timeout_and_invalid_server_return_incomplete_results(self):
        for program in ("import time; time.sleep(60)", "print('invalid')"):
            with patch.object(probe, "_COMMAND", [sys.executable, "-c", program]), \
                    patch.object(probe, "_TIMEOUT", 0.5):
                report = probe.discover("codex", self.locations, self.expected)
            self.assertFalse(report["ready"])
            self.assertTrue(report["problems"])

    def test_ephemeral_thread_cannot_report_another_process_as_live(self):
        program = """
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if method == "initialized":
        continue
    if method == "initialize":
        response = {}
    elif method == "thread/start":
        assert request["params"]["ephemeral"]
        response = {"thread": {"id": "T"}}
    elif method == "mcpServerStatus/list":
        assert request["params"]["threadId"] == "T"
        response = {"data": [{"name": "example", "tools": {"warudo_status": {}}}]}
    elif method == "mcpServer/tool/call":
        assert request["params"]["threadId"] == "T"
        assert request["params"]["tool"] == "warudo_status"
        response = {"structuredContent": {"pid": 7}}
    else:
        raise RuntimeError()
    print(json.dumps({"id":request["id"], "result":response}),flush=True)
"""
        with patch.object(probe, "_COMMAND", [sys.executable, "-c", program]):
            for pid in (None, 7, 8):
                result = probe.bridge_session(self.root, "example", ["warudo_status"], pid)
                self.assertTrue(result["listed"])
                self.assertEqual(result["live"], pid == 7)
