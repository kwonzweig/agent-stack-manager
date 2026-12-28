import json
import os
from pathlib import Path
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch

from asm_app import minimum_bridge as bridge


class MinimumBridgeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.base = self.home / ".warudo-agent-bridge"
        self.client = self.base / "app" / bridge.ENTRY
        self.client.parent.mkdir(parents=True)
        self.client.touch()
        self.node = self.base / "bin/node.exe"
        self.node.parent.mkdir()
        self.node.touch()
        self.spec = dict(bin=bridge.ENTRY, version="1", tools=["warudo_status"])
        self.target = self.home / "Warudo.exe"
        self.target.touch()
        (self.home / "Warudo_Data/StreamingAssets").mkdir(parents=True)
        env = patch.object(os, "environ", {**os.environ, "WARUDO_AGENT_BRIDGE_HOME": "", "CLAUDE_CONFIG_DIR": ""})
        env.start()
        self.addCleanup(env.stop)

    def check(self, app="codex", apply=False, target=None):
        with patch.object(bridge, "_run", return_value=b"v22.0.1"), patch.object(bridge, "_tools", return_value=1):
            return bridge.reconcile(self.spec, None, app, apply, self.home,
                                    self.home / ".codex", self.home / ".claude", target=target)

    @unittest.skipUnless(os.name == "nt", "Windows exclusive configuration handle")
    def test_append_only_and_idempotent(self):
        for app, relative, text, parse, key in [
            ("codex", ".codex/config.toml", '# keep\r\n[mcp_servers.other]\ncommand="other"\n',
             tomllib.loads, "mcp_servers"),
            ("claude", ".claude.json", '{"projects":{"p":{"mcpServers":{}}}, "mcpServers": {"other":{}}}',
             json.loads, "mcpServers"),
        ]:
            with self.subTest(app=app):
                path = self.home / relative
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(text.encode())
                self.assertEqual(self.check(app)["added"], [])
                self.assertEqual(path.read_bytes(), text.encode())
                result = self.check(app, True)
                self.assertEqual(result["problems"], [])
                self.assertTrue(result["registered"])
                self.assertFalse(result["ready"])
                self.assertEqual(Path(result["backup"]).read_bytes(), text.encode())
                saved = path.read_bytes()
                actual = parse(saved.decode())
                server = actual[key].pop(bridge.SERVER)
                self.assertEqual(server["args"], [str(self.client), "mcp", "--no-auto-lease"])
                self.assertEqual(actual, parse(text))
                self.assertEqual(self.check(app, True)["added"], [])
                self.assertEqual(path.read_bytes(), saved)

    @unittest.skipUnless(os.name == "nt", "Windows exclusive configuration handle")
    def test_concurrent_edit(self):
        path = self.home / ".claude.json"
        path.write_bytes(b'{"other":1}')
        with self.assertRaises(ValueError):
            bridge._save(path, b"{}", b'{"new":2}')
        self.assertEqual(path.read_bytes(), b'{"other":1}')

    def test_existing_registration_is_never_overwritten(self):
        path = self.home / ".claude.json"
        raw = json.dumps({"mcpServers": {bridge.SERVER: {"command": "other", "args": []}}}).encode()
        path.write_bytes(raw)
        result = self.check("claude", True)
        self.assertTrue(result["problems"])
        self.assertEqual(path.read_bytes(), raw)
        self.assertFalse(result["added"])

    def test_blocked_tool_keeps_registration_untouched(self):
        path = self.home / ".codex/config.toml"
        path.parent.mkdir()
        raw = (f'[mcp_servers.{bridge.SERVER}]\ncommand={json.dumps(str(self.node))}\n'
               f'args=[{json.dumps(str(self.client))},"mcp"]\ndisabled_tools=["warudo_status"]\n').encode()
        path.write_bytes(raw)
        result = self.check(apply=True)
        self.assertTrue(result["problems"])
        self.assertEqual(path.read_bytes(), raw)
        self.assertFalse(result["registered"])

    def test_no_auto_install_while_running(self):
        result = dict(actions=[], added=[])
        with patch.object(bridge, "_processes", return_value=[{"ProcessId": 1}]), patch.object(
                bridge.subprocess, "run", return_value=type("Bundle", (), {"stdout": b"// WARUDO Agent Bridge runtime 1"})):
            with self.assertRaisesRegex(ValueError, "deferred"):
                bridge._runtime(self.home, self.node, self.target, True, result)
        self.assertFalse((self.home / "Warudo_Data/StreamingAssets/Playground").exists())

    def test_mismatched_process_never_calls_mailbox(self):
        other = self.home / "other/Warudo.exe"
        other.parent.mkdir()
        other.touch()
        processes = [{"ProcessId": 4, "ExecutablePath": str(other)}]
        with patch.object(bridge, "_processes", return_value=processes), patch.object(bridge, "_run") as run:
            with self.assertRaisesRegex(ValueError, "target"):
                bridge._live([], self.base, self.target, self.spec, {})
            run.assert_not_called()

    def test_live_checks_only_read_operations_and_summarize(self):
        state = dict(pid=5, stopped=False, home=str(self.base), sessionId="session",
                     heartbeatEpoch=int(time.time() * 1000) - 100, version="1")
        (self.base / "runtime").mkdir()
        (self.base / "runtime/state.json").write_text(json.dumps(state))
        other = self.home / "other/Warudo.exe"
        other.parent.mkdir()
        other.touch()
        processes = [{"ProcessId": 5, "ExecutablePath": str(self.target)}, {"ProcessId": 6, "ExecutablePath": str(other)}]
        replies = [json.dumps(dict(sessionId="session", ok=True, operation=op, data=data)) for op, data in
                   [("status", state), ("scene.get", {"name": "private", "assets": []}), ("plugin.list", [])]]
        report = dict(registered=True)
        with patch.object(bridge, "_processes", return_value=processes), patch.object(bridge, "_run", side_effect=replies) as run:
            bridge._live([], self.base, self.target, self.spec, report)
        self.assertTrue(report["ready"])
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual([call.args[0][:-2] for call in run.call_args_list],
                         [["status"], ["call", "scene.get"], ["call", "plugin.list"]])
        duplicate = other.parent / "Warudo_Data/StreamingAssets/Playground" / bridge.RUNTIME
        duplicate.parent.mkdir(parents=True)
        duplicate.touch()
        with patch.object(bridge, "_processes", return_value=processes), patch.object(bridge, "_run") as run:
            with self.assertRaisesRegex(ValueError, "competing"):
                bridge._live([], self.base, self.target, self.spec, report)
            run.assert_not_called()

    def test_mcp_requires_exact_tools_and_modern_cache_metadata(self):
        init = {"id": 1, "result": {"serverInfo": {"name": bridge.SERVER, "version": "1"}}}
        tools = {"id": 2, "result": {"tools": [{"name": "warudo_status"}]}}
        with patch.object(bridge, "_run") as run:
            run.return_value = json.dumps(init) + "\n" + json.dumps(tools)
            with self.assertRaises(ValueError):
                bridge._tools([], self.spec)
            tools["result"].update(ttlMs=0, cacheScope="private")
            run.return_value = json.dumps(init) + "\n" + json.dumps(tools)
            self.assertEqual(bridge._tools([], self.spec), 1)
            with self.assertRaises(ValueError):
                bridge._tools([], {**self.spec, "tools": ["other"]})
