"""Add a local WARUDO stdio bridge without running the upstream migration installer."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import tomllib
import uuid


SERVER = "warudo-agent-bridge"
ENTRY = "bin/warudo-agent-bridge.mjs"
RUNTIME = "WarudoAgentBridge.cs"


def _base(home):
    override = os.environ.get("WARUDO_AGENT_BRIDGE_HOME", "")
    return Path(override) if override.strip() else home / ".warudo-agent-bridge"


def installed(home):
    return (_base(home) / "app" / ENTRY).is_file()


def _unique(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("Duplicate JSON keys. Review the existing configuration.")
    return obj


def _claude_insert(text, data, desired):
    """Insert just inside the root or its top-level mcpServers object."""
    decoder = json.JSONDecoder()
    index = text.index("{") + 1
    if "mcpServers" not in data:
        member = {"mcpServers": {SERVER: desired}}
        existing = data
    else:
        existing = data["mcpServers"]
        member = {SERVER: desired}
        for name in data:
            _, end = decoder.raw_decode(text, index + len(text[index:]) - len(text[index:].lstrip()))
            index = text.index(":", end) + 1
            if name == "mcpServers":
                index = text.index("{", index) + 1
                break
            _, end = decoder.raw_decode(text, index + len(text[index:]) - len(text[index:].lstrip()))
            index = text.index(",", end) + 1
    insertion = json.dumps(member, ensure_ascii=False)[1:-1] + ("," if existing else "")
    return text[:index] + insertion + text[index:]


def _registration(path, app, desired):
    """Keep unrelated config bytes, including comments and formatting."""
    original = path.read_bytes() if path.exists() else None
    text = original.decode("utf-8") if original is not None else ""
    if app == "codex":
        data = tomllib.loads(text)
        servers = data.get("mcp_servers", {})
        section = f"\n[mcp_servers.{SERVER}]\n"
        updated = text + section + "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in desired.items())
        parse = tomllib.loads
    else:
        def parse(raw):
            return json.loads(raw, object_pairs_hook=_unique)

        text = "{}" if original is None else text
        data = parse(text)
        servers = data.get("mcpServers", {})
        if SERVER in data.get("disabledMcpServers", []):
            raise ValueError("The user disabled this MCP server.")
        updated = _claude_insert(text, data, desired)
    if not isinstance(servers, dict) or SERVER.replace("-", "_") in servers:
        raise ValueError("Invalid or legacy MCP configuration. Preserved for review.")
    if SERVER in servers:
        return servers[SERVER], None, None
    servers[SERVER] = desired
    data["mcp_servers" if app == "codex" else "mcpServers"] = servers
    if parse(updated) != data:
        raise ValueError("Cannot add the MCP server without changing other settings.")
    return None, original, updated.encode("utf-8")


def _save(path, before, after):
    path.parent.mkdir(parents=True, exist_ok=True)
    if before is None:
        with path.open("xb") as stream:
            stream.write(after)
        return
    # Exclusive Windows handle protects the compare, backup and write from other clients.
    import ctypes
    import msvcrt
    from ctypes import wintypes

    open_file = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    handle = open_file(str(path), 0xC0000000, 0, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    with os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY), "r+b") as stream:
        if stream.read() != before:
            raise ValueError("Configuration changed during review. Run the check again.")
        backup = path.with_name(path.name + "." + uuid.uuid4().hex + ".bak")
        with backup.open("xb") as copy:
            copy.write(before)
            copy.flush()
            os.fsync(copy.fileno())
        stream.seek(0)
        stream.write(after)
        stream.flush()
        os.fsync(stream.fileno())
        return str(backup)


def _run(command, payload=None):
    result = subprocess.run(command, input=payload, capture_output=True, timeout=15,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise ValueError(f"Bridge check failed (exit {result.returncode}).")
    return result.stdout


def _tools(command, spec):
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    calls = [{"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
              "capabilities": {}, "clientInfo": {"name": "asm", "version": "1"}}},
             {"id": 2, "method": "tools/list", "params": {"_meta": meta}}]
    payload = "".join(json.dumps({"jsonrpc": "2.0", **call}) + "\n" for call in calls)
    replies = {row["id"]: row["result"] for row in map(json.loads, _run(command, payload.encode()).splitlines())}
    listing = replies[2]
    names = [tool["name"] for tool in listing["tools"]]
    if (replies[1]["serverInfo"]["name"] != SERVER or replies[1]["serverInfo"]["version"] != spec["version"]
            or sorted(names) != sorted(spec["tools"]) or type(listing.get("ttlMs")) is not int or listing["ttlMs"] < 0
            or listing.get("cacheScope") not in ("private", "public")):
        raise ValueError("Unexpected MCP version, tool list or cache metadata.")
    return len(names)


def _processes():
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = ("$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "$p=@(Get-CimInstance Win32_Process -Filter \"Name='Warudo.exe'\" | "
              "Select-Object ProcessId,ExecutablePath); ConvertTo-Json -InputObject $p -Compress")
    return json.loads(_run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script]).decode("utf-8-sig"))


def _runtime(root, node, target, apply, report):
    streaming = target.parent / "Warudo_Data/StreamingAssets"
    playground = streaming / "Playground"
    dest = playground / "WarudoAgentBridge" / RUNTIME
    if target.name.lower() != "warudo.exe" or not target.is_file() or not streaming.is_dir():
        raise ValueError("Invalid WARUDO executable or missing StreamingAssets.")
    if dest.resolve() != dest or any(p.name.lower() == "agentbridgeplugin.cs" or
            p.name.lower() == RUNTIME.lower() and p != dest or
            p != dest and b"class AgentBridgePlugin" in p.read_bytes()
            for p in playground.rglob("*.cs")):
        raise ValueError("Conflicting or redirected Playground runtime. Review manually.")
    js = ("import {bundleRuntime} from './src/runtime-bundle.mjs';"
          "import {VERSION} from './src/version.mjs';"
          "process.stdout.write(bundleRuntime('./runtime',VERSION))")
    bundle = subprocess.run([str(node), "--input-type=module", "-e", js], cwd=root,
                            check=True, capture_output=True, timeout=15).stdout
    if not bundle.startswith(b"// WARUDO Agent Bridge runtime "):
        raise ValueError("Unexpected runtime bundle.")
    if dest.is_file():
        if dest.read_bytes() != bundle:
            raise ValueError("Existing runtime differs from the client bundle. Preserved.")
        report["runtime"] = True
        return
    if dest.parent.exists() or _processes():
        raise ValueError("Runtime addition deferred. Check the existing folder and close WARUDO first.")
    report["actions"].append("Add the missing Playground runtime while WARUDO is closed.")
    if apply:
        with tempfile.TemporaryDirectory(dir=streaming) as staging:
            file = Path(staging) / RUNTIME
            file.write_bytes(bundle)
            dest.parent.mkdir(parents=True)
            if _processes():
                dest.parent.rmdir()
                raise ValueError("WARUDO started during staging. Runtime addition deferred.")
            file.rename(dest)  # Windows refuses an existing destination.
        report["added"].append(str(dest))
        report["runtime"] = True


def _live(command, base, target, spec, report):
    processes = _processes()
    if not processes:
        report["actions"].append("Waiting for WARUDO to start.")
        return
    matches = []
    for process in processes:
        if not process["ExecutablePath"]:
            raise ValueError("Cannot identify every running target.")
        exe = Path(process["ExecutablePath"]).resolve(strict=True)
        if exe == target:
            matches.append(process["ProcessId"])
            continue
        other = exe.parent / "Warudo_Data/StreamingAssets/Playground"
        if any(p.name.lower() in {"agentbridgeplugin.cs", RUNTIME.lower()} or
               b"class AgentBridgePlugin" in p.read_bytes() for p in other.rglob("*.cs")):
            raise ValueError("Another running WARUDO has a competing runtime.")
    if len(matches) != 1:
        raise ValueError("Running WARUDO does not uniquely match the approved target.")
    pid = matches[0]
    state = json.loads((base / "runtime/state.json").read_bytes())
    if (state["pid"] != pid or state["stopped"] or Path(state["home"]) != base or
            not 0 <= time.time() * 1000 - state["heartbeatEpoch"] <= 5000):
        raise ValueError("No fresh heartbeat for the approved target.")
    for op in ("status", "scene.get", "plugin.list"):
        args = ["status"] if op == "status" else ["call", op]
        reply = json.loads(_run([*command, *args, "--timeout-ms", "3000"]))
        if not reply["ok"] or reply["sessionId"] != state["sessionId"] or reply["operation"] != op:
            raise ValueError(f"Target session changed or failed during {op}.")
        data = reply["data"]
        if op == "status" and (data["pid"] != pid or data["version"] != spec["version"] or data.get("configError")
                               or data["sessionId"] != state["sessionId"] or Path(data["home"]) != base or data["stopped"]):
            raise ValueError("Live runtime does not match the approved target.")
        if op == "scene.get" and (not data.get("name") or not isinstance(data.get("assets"), list)):
            raise ValueError("No active scene was verified.")
        if op == "plugin.list" and not isinstance(data, list):
            raise ValueError("Invalid plugin list.")
        report[op] = data is not None
    report.update(pid=pid, ready=report["registered"] and all(report[k] for k in ("status", "scene.get", "plugin.list")))


def reconcile(spec, checkout, app, apply, home, codex_home, claude_home, *, target=None):
    report = dict(actions=[], problems=[], added=[], tools=0, ready=False, registered=False,
                  client_ready=False, runtime=False, pid=None)
    try:
        if os.name != "nt" or app not in ("codex", "claude"):
            raise ValueError("Local WARUDO requires Windows and a supported host.")
        base = _base(home)
        root = base / "app" if installed(home) else checkout
        if not base.is_absolute() or (root and not root.is_absolute()):
            raise ValueError("Use absolute client and mailbox paths.")
        if not root or spec["bin"] != ENTRY or not (root / ENTRY).is_file():
            raise ValueError("A verified bridge checkout or installed client is required.")
        node = base / "bin/node.exe"
        if not node.is_file():
            found = shutil.which("node.exe")
            if not found:
                raise ValueError("Node.js is missing.")
            node = Path(found).resolve()
        if int(_run([str(node), "--version"]).strip().lstrip(b"v").split(b".")[0]) < 20:
            raise ValueError("Node.js 20 or newer is required.")
        entry = root / ENTRY
        desired = {"command": str(node), "args": [str(entry), "mcp", "--no-auto-lease"]}
        claude_dir = claude_home if os.environ.get("CLAUDE_CONFIG_DIR") or claude_home != home / ".claude" else home
        path = codex_home / "config.toml" if app == "codex" else claude_dir / ".claude.json"
        if path.resolve() != path or (path.exists() and path.stat().st_nlink != 1):
            raise ValueError("Linked user configuration requires manual review.")
        current, before, after = _registration(path, app, desired)
        if after is None:
            if (current.get("enabled", True) is not True or current.get("disabled") or current.get("disabled_tools")
                    or sorted(current.get("enabled_tools", spec["tools"])) != sorted(spec["tools"]) or
                    current.get("type", "stdio") != "stdio" or current.get("url") or
                    Path(current["command"]) != node or current["args"] not in (desired["args"], desired["args"][:2])
                    or current.get("env") or current.get("env_vars")):
                raise ValueError("Existing MCP registration differs. Preserved for review.")
            report["registered"] = True
        else:
            report["actions"].append(f"Add {SERVER} to the {app} user configuration.")
        report["tools"] = _tools([str(node), *desired["args"]], spec)
        report["client_ready"] = True
        if after is not None and apply:
            report["backup"] = _save(path, before, after)
            report["added"].append(f"{app}:{SERVER}")
            report["registered"] = True
        if target is None:
            report["actions"].append("Waiting for an approved WARUDO executable.")
        else:
            _runtime(root, node, target, apply, report)
            if report["runtime"]:
                _live([str(node), str(entry)], base, target, spec, report)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        report["problems"].append(str(error))
    return report
