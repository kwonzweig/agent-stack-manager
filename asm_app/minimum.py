"""Apply a reviewed minimum in user scope. Never replace an occupied skill path."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

import yaml

from .minimum_probe import bridge_session, discover, _list_skills

URL = "https://github.com/"
PART = r"[a-zA-Z0-9_][a-zA-Z0-9._-]*"


def validate_repo(repo, commit):
    if not re.fullmatch(PART + "/" + PART, repo) or not re.fullmatch("[a-f0-9]{40}", commit):
        raise ValueError("Expected a GitHub owner/repo and a reviewed commit")


def validate_entry(name, path):
    if not re.fullmatch(PART, name) or path not in ("SKILL.md", f"skills/{name}/SKILL.md"):
        raise ValueError("Check the published skill name or layout")


def git(folder, *args):
    return subprocess.check_output(
        ["git", "-C", str(folder), "-c", "core.longpaths=true", *args], encoding="utf8",
        stderr=subprocess.PIPE, timeout=180, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    ).strip()


def valid_source(path, repo, rev):
    if not (path / ".git").is_dir():
        return False
    try:
        url = git(path, "remote", "get-url", "origin").removesuffix(".git")
        return (url.casefold() in ((URL+repo).casefold(), ("git@github.com:"+repo).casefold())
                and git(path, "rev-parse", "HEAD") == rev
                and not git(path, "status", "--porcelain", "--untracked-files=all"))
    except (OSError, subprocess.SubprocessError):
        return False


def verify_tree(path, spec):
    published = {str(p.relative_to(path).as_posix()) for p in (path/"skills").rglob("SKILL.md")}
    if (path/"SKILL.md").is_file():
        published.add("SKILL.md")
        # Publishers sometimes mirror the root skill inside skills/<name>.
        for name in spec["skills"]:
            duplicate = f"skills/{name}/SKILL.md"
            if duplicate in published and (path/duplicate).read_bytes() == (path/"SKILL.md").read_bytes():
                published.remove(duplicate)
    if published != set(spec["skills"].values()):
        raise ValueError("Source coverage changed. Review the full skill tree.")
    for name, rel in spec["skills"].items():
        file = path/rel
        if not file.resolve().is_relative_to(path.resolve()):
            raise ValueError("Skill resolves outside the reviewed source")
        parts = file.read_text(encoding="utf-8-sig").split("---", 2)
        if len(parts) != 3 or yaml.safe_load(parts[1])["name"] != name:
            raise ValueError("Unexpected published skill name")


def cache_source(root, repo, spec):
    rev = spec["commit"]
    validate_repo(repo, rev)
    path = root / repo / rev
    if not os.path.lexists(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            staging = Path(tmp)/"source"
            staging.mkdir()
            git(staging, "init", "-q")
            git(staging, "remote", "add", "origin", URL+repo+".git")
            git(staging, "fetch", "-q", "--no-tags", "--depth=1", "origin", rev)
            git(staging, "checkout", "-q", "--detach", rev)
            if not valid_source(staging, repo, rev):
                raise ValueError(f"Unverified checkout: {repo}")
            if os.path.lexists(path):
                raise FileExistsError(path)
            staging.rename(path)
    if not valid_source(path, repo, rev):
        raise ValueError(f"Preserved a changed or incomplete cache: {repo}")
    return path


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def connect(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(target):
        raise FileExistsError(target)
    if os.name == "nt":
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                        "$ErrorActionPreference='Stop'; New-Item -ItemType Junction "
                        "-Path $env:ASM_LINK -Target $env:ASM_SOURCE | Out-Null"],
                       env={**os.environ, "ASM_LINK": str(target), "ASM_SOURCE":str(source)},
                       check=True, timeout=30, capture_output=True)
    else:
        target.symlink_to(source, target_is_directory=True)
    if not target.samefile(source):
        raise ValueError("Link target changed")


def matching_copies(folder, rel, candidates):
    original = folder / rel
    if not original.is_file() or not original.resolve().is_relative_to(folder.resolve()):
        return []
    content = original.read_bytes().replace(b"\r\n", b"\n")
    return [p for p in candidates if p.is_file() and p.read_bytes().replace(b"\r\n", b"\n") == content]


def install_skills(specs, app, apply, home, codex, claude, fetch, inventory=()):
    roots = [home/".agents/skills", codex/"skills"] if app == "codex" else [claude/"skills"]
    selection = read_json(home/".personal-kit/skill-selection.json").get(app, {})
    excluded = {r["name"] if isinstance(r, dict) else r for r in selection.get("excluded", [])}
    selected = selection.get("selected", [])
    locks = read_json(home/".agents/.skill-lock.json").get("skills", {})
    prior = read_json(codex/"managed-skills/inventory.json")
    plugins = {}
    for item in inventory:
        key = item["name"].rsplit(":", 1)[-1]
        if item.get("enabled") is False:
            excluded.add(key)
        elif item.get("scope") in ("user", "system", "admin") and item.get("path"):
            plugins.setdefault(key, []).append(Path(item["path"]).parent)
    report = dict(added=[], missing={}, problems=[], reused=0, reusedRevisions={})
    paths = {}
    for repo, spec in specs.items():
        if "skills" not in spec:
            continue
        validate_repo(repo, spec["commit"])
        previous = spec.get("reuseCommits", [])
        if not isinstance(previous, list):
            raise ValueError("Expected a list of reviewed revisions")
        for rev in previous:
            validate_repo(repo, rev)
        old_sources = []
        for old in prior.values():
            if old.get("url", "").removesuffix(".git").casefold() == (URL+repo).casefold():
                folder = Path(old["source"])
                if folder.is_absolute() and valid_source(folder, repo, spec["commit"]):
                    old_sources.append(folder)
        missing = {}
        unknown = {}
        for name, rel in spec["skills"].items():
            validate_entry(name, rel)
            paths[name] = []
            if name in excluded:
                report["problems"].append(f"Excluded: {name}")
                continue
            candidates = [root/name for root in roots]
            receipts = [r for r in selected if r.get("name") == name]
            recorded = [Path(r["path"]) for r in receipts if r.get("path") and
                        r["source"].removesuffix(".git").casefold() == (URL+repo).casefold()
                        and r.get("sourcePath") == rel]
            candidates.extend(plugins.get(name, []))
            candidates.extend(p.parent for p in recorded if p.is_absolute()
                              and any(p.is_relative_to(root) for root in roots))
            lock = locks.get(name, {})
            if (app == "codex" and lock.get("source", "").casefold() == repo.casefold()
                    and lock.get("skillPath") == rel):
                recorded.append(home/".agents/skills"/name/"SKILL.md")
            allowed = [p.resolve() for p in recorded] + [(p/rel).resolve() for p in old_sources]
            found = [d / "SKILL.md" for d in dict.fromkeys(candidates) if os.path.lexists(d)]
            for item in found:
                if not item.is_file():
                    continue
                resolved = item.resolve()
                if resolved in allowed or resolved == (home/".asm/sources"/repo/spec["commit"]/rel).resolve():
                    paths[name].append(item)
            if paths[name]:
                report["reused"] += 1
            elif found:
                unknown[name] = found
            elif receipts and not recorded:
                report["problems"].append(f"Different selected source: {name}")
            else:
                missing[name] = rel

        if not apply:
            for name in unknown:
                report["problems"].append(f"Verify occupied path: {name}")
            if missing:
                report["missing"][repo] = list(missing)
            continue
        if not (missing or unknown):
            continue
        try:
            folder = old_sources[0] if old_sources else fetch(repo, spec)
            verify_tree(folder, spec)
            for name, candidates in unknown.items():
                rel = spec["skills"][name]
                paths[name] = matching_copies(folder, rel, candidates)
                for rev in previous:
                    if paths[name]:
                        break
                    # An older checkout can attest an existing file only. Never link from it.
                    try:
                        source = fetch(repo, {**spec, "commit": rev})
                        paths[name] = matching_copies(source, rel, candidates)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        continue
                    if paths[name]:
                        report["reusedRevisions"][name] = rev
                if paths[name]:
                    report["reused"] += 1
                else:
                    report["problems"].append(f"Preserved occupied path: {name}")
            if missing:
                report["missing"][repo] = list(missing)
            for name, rel in missing.items():
                dest = roots[0]/name
                if any(os.path.lexists(d/name) for d in roots):
                    report["problems"].append(f"Path became occupied: {name}")
                    continue
                connect((folder/rel).parent, dest)
                paths[name].append(dest/"SKILL.md")
                report["added"].append(name)
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            report["problems"].append(f"{repo}: {type(err).__name__} while checking source or adding links")
    return report, paths


@contextmanager
def locked(root, apply):
    if not apply:
        yield
        return
    root.mkdir(parents=True, exist_ok=True)
    # Kernel releases this lock on normal exit and on a crashed worker.
    with (root/"apply.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if not handle.tell():
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            until = time.monotonic()+240
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > until:
                        raise
                    time.sleep(.25)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def read_preset(root, app):
    policy = yaml.safe_load((root/"minimum.yml").read_text(encoding="utf8"))
    if (policy["mode"] != "add-missing-only" or policy["scope"] != "user-global"
            or app not in policy["targets"] or not re.fullmatch(PART, policy["preset"])):
        raise ValueError("Not a user minimum for this app")
    package = root/"packages"/policy["preset"]/"apm.yml"
    apm = yaml.safe_load(package.read_text(encoding="utf8"))
    if apm["name"] != policy["preset"] or app not in apm["targets"]:
        raise ValueError("APM target mismatch")
    entries = read_json(root/"expected.json")
    pins = {**policy.get("stackPins", {}), **policy["required"]}
    manager = policy["manager"]
    if manager.get("includePublishedSkills"):
        pins[manager["git"].removeprefix(URL)] = manager["commit"]
    if not pins or {repo:s["commit"] for repo,s in entries.items()} != pins:
        raise ValueError("Expected sources differ from the reviewed minimum")
    choices = apm["x-app-selections"]
    reviewed = set()
    for dep in apm["dependencies"]["apm"]:
        if isinstance(dep, str):
            key = dep
        else:
            prefix = dep["git"].removeprefix(URL).removesuffix(".git")
            key = prefix + ("/"+dep["path"] if dep.get("path") else "") + "#" + dep["ref"]
        if choices[key][app] is True:
            reviewed.add(key.split("#")[0])
    names = set()
    bridge = policy.get("bridge", {})
    for repo, spec in entries.items():
        validate_repo(repo, spec["commit"])
        if repo == bridge.get("repo"):
            if (bridge["id"] != "warudo-agent-bridge" or not spec.get("tools")
                    or choices["mcp:"+bridge["id"]][app] is not True
                    or not any(s.get("name") == bridge["id"] and s.get("transport") == "stdio"
                               for s in apm["dependencies"]["mcp"])):
                raise ValueError("Missing local MCP selection")
            continue
        if not spec["skills"]:
            raise ValueError(f"Empty skill repository: {repo}")
        for name, rel in spec["skills"].items():
            validate_entry(name, rel)
            key = (repo + "/" + rel.removesuffix("SKILL.md")).rstrip("/")
            if key not in reviewed or name.casefold() in names:
                raise ValueError(f"Missing selection or duplicate skill: {name}")
            names.add(name.casefold())
            reviewed.remove(key)
    if reviewed or (bridge and bridge["repo"] not in entries):
        raise ValueError("Review all APM components before installation")
    return entries, bridge


def run(root, cwd, app, apply, target):
    entries, bridge = read_preset(root, app)
    home = Path.home()
    cache = home/".asm"
    codex = Path(os.getenv("CODEX_HOME") or home/".codex").resolve()
    claude = Path(os.getenv("CLAUDE_CONFIG_DIR") or home/".claude").resolve()

    def fetch(repo, spec):
        return cache_source(cache/"sources", repo, spec)

    with locked(cache, apply):
        inventory = []
        if app == "codex":
            data = _list_skills([home])
            if len(data) != 1 or data[0].get("errors"):
                raise ValueError("Cannot establish user skill inventory")
            inventory = data[0]["skills"]
        report, paths = install_skills(entries, app, apply, home, codex, claude, fetch, inventory)
        server = {"ready": True, "added": [], "problems": []}
        if bridge:
            from . import minimum_bridge
            repo = bridge["repo"]
            spec = {**bridge, **entries[repo]}
            folder = cache/"sources"/repo/spec["commit"]
            try:
                if os.name == "nt" and not minimum_bridge.installed(home) and (apply or folder.exists()):
                    folder = fetch(repo, spec)
                else:
                    folder = None
                server = minimum_bridge.reconcile(spec, folder, app, apply, home, codex, claude, target=target)
            except (ValueError, OSError, subprocess.SubprocessError) as err:
                server = dict(ready=False, added=[], problems=[type(err).__name__+" preparing MCP source"])
    locations = dict(neutral=home, repo=root.parent, cwd=cwd)
    if app == "claude":
        from . import minimum_claude
        discovery = minimum_claude.discover(locations, paths)
    else:
        discovery = discover(app, locations, paths)
    if app == "codex" and bridge and server.get("registered") and server.get("client_ready"):
        proof = bridge_session(cwd, bridge["id"], spec["tools"], server.get("pid") if server["ready"] else None)
        server["codex"] = proof
        server["ready"] = server["ready"] and proof["listed"] and proof["live"]
    return dict(app=app, apply=apply, skills=report, discovery=discovery, bridge=server,
                session="verify-in-worker")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--preset", type=Path, required=True)
    p.add_argument("--app", choices=["codex", "claude"], required=True)
    p.add_argument("--apply", action="store_true", help="Add missing global bindings for the selected app")
    p.add_argument("--cwd", type=Path, default=Path.cwd())
    p.add_argument("--warudo-exe", type=Path, help="Explicit, approved local target. Omit to leave runtime alone.")
    args = p.parse_args()
    try:
        if args.warudo_exe and not args.warudo_exe.is_absolute():
            p.error("Provide an absolute target path")
        result = run(args.preset.resolve(strict=True), args.cwd.resolve(strict=True),
                     args.app, args.apply, args.warudo_exe)
    except (ValueError, TypeError, KeyError, OSError, yaml.YAMLError, subprocess.SubprocessError) as err:
        p.exit(1, f"Minimum check stopped: {err}\n")
    print(json.dumps(result, indent=2))
    return 0 if (not result["skills"]["problems"] and result["discovery"]["ready"]
                 and result["bridge"]["ready"]) else 2


if __name__ == "__main__":
    sys.exit(main())
