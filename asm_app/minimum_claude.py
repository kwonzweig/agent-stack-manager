"""Check user skill discovery in fresh Claude Code SDK sessions, without a prompt.

Only send the initialize control frame. Do not forward account metadata, settings,
child output or other session data. MCP, hooks and automatic updates stay off.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess


def desktop_cli():
    if root := os.environ.get("LOCALAPPDATA"):
        hits = list((Path(root) / "Claude-Data").glob("*/claude-code/*/*/claude.exe"))
        if hits:
            return max(hits, key=lambda p: p.stat().st_mtime_ns)
    if cli := shutil.which("claude"):
        return Path(cli)
    raise FileNotFoundError("Claude Code executable not found")


def skills(cli, cwd):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_", "CLAUDE_CODE_OAUTH_"))}
    env.update(dict.fromkeys((
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_AUTOUPDATER",
        "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING", "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", "CLAUDE_CODE_DISABLE_TERMINAL_TITLE",
        "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL", "CLAUDE_CODE_DISABLE_PLUGIN_AUTOUPDATE",
        "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY", "CLAUDE_CODE_SKIP_PROMPT_HISTORY",
    ), "1"))
    # --bare and --restricted suppress automatic discovery of personal skills.
    args = [str(cli), "--setting-sources", "user", "--strict-mcp-config",
            "--settings", json.dumps({"disableAllHooks": True, "autoMemoryEnabled": False}),
            "--no-session-persistence", "--print", "--input-format", "stream-json",
            "--output-format", "stream-json", "--verbose", "--tools", ""]
    request = dict(type="control_request", request_id="skill_probe",
                   request=dict(subtype="initialize", hooks={}))
    response = subprocess.run(args, cwd=cwd, env=env, timeout=20, encoding="utf8",
                              input=json.dumps(request) + "\n", capture_output=True)
    if response.returncode:
        raise RuntimeError("Claude Code initialization failed")
    for line in response.stdout.splitlines():
        row = json.loads(line)
        if row.get("type") != "control_response":
            continue
        payload = row.get("response", {})
        if payload.get("request_id") != request["request_id"] or payload.get("subtype") != "success":
            continue
        data = payload["response"]
        return [c["name"] for c in data["commands"] if not c.get("builtin")]
    raise RuntimeError("Claude Code did not report its commands")


def discover(locations: dict[str, Path], expected: dict[str, list[Path]]) -> dict:
    """Check literal user commands and the installed files verified by the caller.

    The initialization reply contains no command paths. It cannot attest which
    copy an older conversation selected, or whether that session can reach MCP.
    """
    report = dict(ready=False, locations={}, problems=[], evidence="fresh-user-session")
    if not locations or not expected:
        report["problems"].append("Discovery requires locations and expected skills.")
        return report
    try:
        cli = desktop_cli()
    except OSError:
        report["problems"].append("Claude Code is unavailable. Check the desktop installation or PATH.")
        return report
    for label, cwd in locations.items():
        try:
            names = skills(cli, cwd.resolve(strict=True))
            missing, conflicting = [], []
            for name, paths in expected.items():
                if name not in names:
                    missing.append(name)
                elif names.count(name) != 1 or not any(p.is_absolute() and p.is_file() for p in paths):
                    conflicting.append(name)
            report["locations"][label] = dict(matched=len(expected) - len(missing) - len(conflicting),
                                               missing=sorted(missing), conflicting=sorted(conflicting))
        except (OSError, AttributeError, TypeError, KeyError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            report["problems"].append(f"Unable to initialize Claude Code for {label}.")
    report["ready"] = not report["problems"] and all(
        row["matched"] == len(expected) for row in report["locations"].values())
    return report
