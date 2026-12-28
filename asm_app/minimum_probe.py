"""Probe fresh skill discovery. A running worker must attest its own session separately."""
from collections import defaultdict
import json
from pathlib import Path
import subprocess
import threading

_COMMAND = ["codex", "app-server"]
_TIMEOUT = 30


def _request(operation):
    # Keep stdin open until the response. Closing it immediately can drop skills/list.
    with subprocess.Popen(_COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as process:
        timer = threading.Timer(_TIMEOUT, process.kill)
        timer.start()

        def send(method, params, request_id=None):
            request = dict(method=method, params=params)
            if request_id is not None:
                request["id"] = request_id
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            if request_id is None:
                return
            for line in process.stdout:
                answer = json.loads(line)
                if not isinstance(answer, dict):
                    raise ValueError("Invalid response")
                if answer.get("id") == request_id:
                    if "error" in answer or not isinstance(answer.get("result"), dict):
                        raise ValueError("Request rejected")
                    return answer["result"]
            raise ValueError("No response")

        try:
            send("initialize", dict(clientInfo=dict(name="asm", version="0.1.0")), 1)
            send("initialized", {})
            return operation(send)
        finally:
            timer.cancel()
            timer.join()
            if process.poll() is None:
                process.kill()


def _list_skills(folders):
    return _request(lambda send: send("skills/list", dict(cwds=list(map(str, folders)),
                                                         forceReload=True), 2)["data"])


def bridge_session(cwd, server, tools, live_pid):
    """Verify a thread-scoped connection. Do not submit a prompt or start inference."""
    def check(send):
        start = send("thread/start", dict(cwd=str(cwd), ephemeral=True, approvalPolicy="never",
                                          sandbox="read-only"), 2)
        thread = start["thread"]["id"]
        rows = send("mcpServerStatus/list", dict(threadId=thread, serverName=server), 3)["data"]
        names = set().union(*(row["tools"] for row in rows if row["name"] == server))
        result = dict(evidence="ephemeral-thread", matched=len(set(tools) & names),
                      listed=set(tools) <= names, live=False)
        if result["listed"] and live_pid:
            reply = send("mcpServer/tool/call", dict(threadId=thread, server=server,
                         tool="warudo_status", arguments={}), 4)
            body = reply.get("structuredContent")
            if not body and reply.get("content"):
                body = json.loads(reply["content"][0]["text"])
            data = body.get("data", body)
            result["live"] = not reply.get("isError") and data.get("pid") == live_pid
        return result
    try:
        return _request(check)
    except (OSError, AttributeError, TypeError, KeyError, ValueError, subprocess.SubprocessError):
        return dict(listed=False, live=False, problem="Could not verify the thread's MCP connection.")


def _check(skills, expected):
    # A bare skill and a namespaced plugin skill can coexist. Two origins for the
    # exact same callable name cannot safely be distinguished by the worker.
    enabled = defaultdict(lambda: defaultdict(set))
    for item in skills:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise ValueError("Invalid skill")
        name = item["name"]
        short = name.rsplit(":", 1)[-1]
        if short not in expected or item.get("enabled") is not True:
            continue
        path = Path(item["path"])
        valid = item.get("scope") in ("user", "admin", "system") and path.is_absolute() and path.is_file()
        enabled[short][name].add(path.resolve() if valid else None)

    missing, conflicting, matched = [], [], 0
    for name, allowed in expected.items():
        candidates = enabled.get(name)
        if not candidates:
            missing.append(name)
        elif any(paths and paths <= allowed and len(paths) == 1 for paths in candidates.values()):
            matched += 1
        else:
            conflicting.append(name)
    return dict(matched=matched, missing=sorted(missing), conflicting=sorted(conflicting))


def discover(app: str, locations: dict[str, Path], expected: dict[str, list[Path]]) -> dict:
    """Check enabled names against trusted global SKILL.md paths in every requested folder."""
    report = dict(ready=False, locations={}, problems=[], evidence="fresh-process")
    problems = report["problems"]
    if app != "codex":
        problems.append("Verify discovery inside the current application session.")
        report["evidence"] = "session-required"
        return report
    if not locations or not expected:
        problems.append("Discovery requires locations and expected skills.")
        return report
    try:
        folders = {label: folder.resolve(strict=True) for label, folder in locations.items()}
        if any(not folder.is_dir() for folder in folders.values()):
            raise ValueError("Invalid working directory")
        allowed = {name: {p.resolve() for p in paths if p.is_absolute()} for name, paths in expected.items()}
        rows = {}
        for row in _list_skills(dict.fromkeys(folders.values())):
            cwd = Path(row["cwd"]).resolve()
            if cwd in rows or not isinstance(row["skills"], list):
                raise ValueError("Invalid discovery data")
            rows[cwd] = row
        for label, folder in folders.items():
            row = rows.get(folder)
            if not row or row.get("errors"):
                problems.append(f"Incomplete discovery for {label}.")
            report["locations"][label] = _check(row["skills"] if row else [], allowed)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
        problems.append("Codex skills/list failed. Check the CLI, directories and response timeout.")
        return report
    report["ready"] = not problems and all(r["matched"] == len(expected) for r in report["locations"].values())
    return report
