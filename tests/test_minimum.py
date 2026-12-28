import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from asm_app import minimum as m


class MinimumTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.dest = self.home / ".agents/skills"
        self.repo = "sample/published"
        self.origin = self.home / "repos/sample/published"
        self.origin.mkdir(parents=True)
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.origin), *args], text=True).strip()
        git("init", "-q")
        git("remote", "add", "origin", "https://github.com/sample/published.git")
        self.skills = {}
        for key in ("first", "second"):
            path = "skills/" + key + "/SKILL.md"
            self.skills[key] = path
            (self.origin / path).parent.mkdir(parents=True)
            (self.origin / path).write_text(f"---\nname: {key}\n---\nUse this.\n")
        (self.origin / "skills/first/helper").write_text("read this too")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "source")
        self.rev = git("rev-parse", "HEAD")
        self.spec = {self.repo: {"commit": self.rev, "skills": self.skills}}
        self.local = self.home / ".codex/skills"

    def run_for(self, apply=True, app="codex"):
        return m.install_skills(self.spec, app, apply, self.home, self.local.parent,
                                self.home / ".claude", lambda repo, spec: self.origin)

    def test_project_copy_does_not_satisfy_global_and_repeat_is_empty(self):
        project = self.home / "project/.agents/skills/first"
        project.mkdir(parents=True)
        (project / "SKILL.md").write_text("custom")
        self.assertFalse(self.run_for(False)[0]["added"])
        self.assertFalse(self.dest.exists())
        result, paths = self.run_for()
        self.assertCountEqual(result["added"], ["first", "second"])
        self.assertTrue((self.dest / "first/helper").samefile(self.origin / "skills/first/helper"))
        self.assertEqual((project / "SKILL.md").read_text(), "custom")
        self.assertEqual(self.run_for()[0]["added"], [])
        self.assertIn("first", paths)

    def test_existing_and_unrelated_are_never_replaced(self):
        for key in ("first", "personal"):
            path = self.local / key
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text("user override")
        result, _ = self.run_for()
        self.assertEqual(result["added"], ["second"])
        self.assertTrue(result["problems"])
        self.assertFalse((self.dest / "first").exists())
        for key in ("first", "personal"):
            self.assertEqual((self.local / key / "SKILL.md").read_text(), "user override")

    def test_preserve_exclusion_and_other_app(self):
        selection = self.home / ".personal-kit/skill-selection.json"
        selection.parent.mkdir()
        original = json.dumps({"codex": {"excluded": [{"name":"second"}]}, "claude":{}})
        selection.write_text(original)
        self.assertEqual(self.run_for()[0]["added"], ["first"])
        self.assertFalse((self.dest / "second").exists())
        self.assertEqual(selection.read_text(), original)
        self.assertFalse((self.home / ".claude").exists())
        self.assertEqual(len(self.run_for(app="claude")[0]["added"]), 2)

    def test_broken_link_is_occupied(self):
        if os.name == "nt":
            self.skipTest("requires Windows symlink privilege")
        self.dest.mkdir(parents=True)
        (self.dest / "first").symlink_to(self.home/"absent")
        result, _ = self.run_for()
        self.assertEqual(result["added"], ["second"])
        self.assertTrue((self.dest / "first").is_symlink())

    def test_unlisted_skill_requires_review_before_exposure(self):
        del self.skills["second"]
        with self.assertRaises(ValueError):
            m.verify_tree(self.origin, self.spec[self.repo])

    def test_reject_source_and_path_traversal(self):
        for repo in ("../outside", "sample/published/other", "https://example.invalid/owner/name", "a/.."):
            with self.assertRaises(ValueError):
                m.validate_repo(repo, self.rev)
        for path in ("../SKILL.md", "skills/../SKILL.md", "/bad/SKILL.md"):
            with self.assertRaises(ValueError):
                m.validate_entry("bad", path)

    def test_edited_cache_is_not_reused(self):
        self.assertTrue(m.valid_source(self.origin, self.repo, self.rev))
        (self.origin / "skills/first/helper").write_text("changed")
        self.assertFalse(m.valid_source(self.origin, self.repo, self.rev))

    def test_reviewed_older_copy_is_reused_but_never_installed(self):
        from shutil import copytree
        old = self.home / "previous"
        copytree(self.origin / "skills", old / "skills")
        first = self.local / "first/SKILL.md"
        first.parent.mkdir(parents=True)
        data = b"---\nname: first\n---\nEarlier instructions.\n"
        first.write_bytes(data.replace(b"\n", b"\r\n"))
        (old / self.skills["first"]).write_bytes(data)
        older = "a" * 40
        self.spec[self.repo]["reuseCommits"] = [older]
        def install():
            return m.install_skills(self.spec, "codex", True, self.home, self.local.parent,
                                    self.home / ".claude",
                                    lambda repo, spec: old if spec["commit"] == older else self.origin)
        result, paths = install()
        self.assertEqual(result["problems"], [])
        self.assertEqual(result["added"], ["second"])
        self.assertEqual(result["reusedRevisions"], {"first": older})
        self.assertEqual(paths["first"], [first])
        self.assertTrue((self.dest / self.skills["second"].removeprefix("skills/")).samefile(
            self.origin / self.skills["second"]))
        self.assertEqual(install()[0]["added"], [])
        first.write_bytes(data + b"local change")
        self.assertIn("Preserved occupied path: first", install()[0]["problems"])
        self.assertEqual(first.read_bytes(), data + b"local change")
        self.assertFalse((self.dest / "first").exists())

    def test_reuse_never_checks_unreviewed_ref(self):
        self.spec[self.repo]["reuseCommits"] = ["main"]
        with self.assertRaises(ValueError):
            self.run_for()
        self.assertFalse(self.dest.exists())

    def test_reviewed_older_source_not_fetched_on_empty_machine(self):
        self.spec[self.repo]["reuseCommits"] = ["a" * 40]
        requested = []
        def fetch(repo, spec):
            requested.append(spec["commit"])
            return self.origin
        result, _ = m.install_skills(self.spec, "codex", True, self.home, self.local.parent,
                                     self.home / ".claude", fetch)
        self.assertEqual(requested, [self.rev])
        self.assertCountEqual(result["added"], ["first", "second"])
