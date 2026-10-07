"""Tests for scripts/release.sh in throwaway git repos, with a fake `docker`."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FAKE_DOCKER = r"""#!/bin/bash
echo "$PWD|$*" >> "$FAKE/calls"
case "$1" in
  compose)
    if [[ "$*" == *lastz-testing* ]]; then
      printf '%s\n' "$TESTBOT_BRANCH" > "$FAKE/lastz.branch"
      printf '%s\n' "$TESTBOT_COMMIT" > "$FAKE/lastz.commit"
      printf '%s\n' "$TESTBOT_TREE" > "$FAKE/lastz.tree"
      touch "$FAKE/lastz-assistant-testing"
    fi ;;
  rm) rm -f "$FAKE/lastz-assistant-testing" ;;
  inspect)
    name="${!#}"
    [ "$name" = lastz-assistant ] || [ -e "$FAKE/$name" ] || exit 1
    case "$3" in
      *Running*) echo true ;;
      *Health*) if [ "$name" = lastz-assistant ] && [ -e "$FAKE/sick" ]; then echo unhealthy; else echo healthy; fi ;;
      *lastz.branch*) cat "$FAKE/lastz.branch" ;;
      *lastz.commit*) cat "$FAKE/lastz.commit" ;;
      *lastz.tree*) cat "$FAKE/lastz.tree" ;;
    esac ;;
esac
"""


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class ReleaseScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.main, self.work = self.tmp / "main", self.tmp / "work"
        fake_bin = self.tmp / "bin"
        for d in (fake_bin, self.tmp / "fake"):
            d.mkdir()
        (fake_bin / "docker").write_text(FAKE_DOCKER)
        (fake_bin / "docker").chmod(0o755)
        (fake_bin / "python").write_text('#!/bin/bash\n[ ! -e "$FAKE/tests-fail" ]\n')
        (fake_bin / "python").chmod(0o755)
        self.env = {
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "FAKE": str(self.tmp / "fake"),
            "PYTHON": str(fake_bin / "python"),
            "RELEASE_WAIT_SECONDS": "1",
            "RELEASE_WAIT_STEP": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        self.git(self.tmp, "init", "-q", "--bare", "-b", "master", "origin.git")
        self.git(self.tmp, "init", "-q", "-b", "master", "main")
        (self.main / "scripts").mkdir()
        shutil.copy(ROOT / "scripts/release.sh", self.main / "scripts/release.sh")
        (self.main / ".gitignore").write_text(".env\n.env.testing\n")
        self.commit(self.main, "bot/main.py", "v1")
        self.git(self.main, "remote", "add", "origin", str(self.tmp / "origin.git"))
        self.git(self.main, "push", "-q", "-u", "origin", "master")
        (self.main / ".env").write_text(
            "DISCORD_TOKEN=prod\nBOT_DATA_DIR=/prod/data\nBOT_BACKUP_DIR=/prod/backups\n"
        )
        self.write_testing_env()
        self.git(self.main, "worktree", "add", "-q", "-b", "feature", str(self.work))

    def write_testing_env(self, **changes: str) -> None:
        values = {
            "BOT_INSTANCE": "testing", "DISCORD_TOKEN": "test", "DEV_GUILD_ID": "1",
            "BOT_DATA_DIR": f"{self.tmp}/t/data", "BOT_BACKUP_DIR": f"{self.tmp}/t/backups",
            **changes,
        }
        (self.main / ".env.testing").write_text("".join(f"{k}={v}\n" for k, v in values.items()))

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, repo: Path, path: str, text: str) -> None:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", path)

    def release(self, *args: str, ok: bool = True) -> str:
        r = subprocess.run(
            ["bash", "scripts/release.sh", *args],
            cwd=self.work, env=self.env, capture_output=True, text=True,
        )
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode == 0, ok, out)
        return out

    def compose_calls(self) -> list[str]:
        calls = self.tmp / "fake/calls"
        return [c for c in calls.read_text().splitlines() if "|compose " in c] if calls.exists() else []

    def assert_not_promoted(self) -> None:
        self.assertEqual((self.main / "bot/main.py").read_text(), "v1")
        self.assertFalse([c for c in self.compose_calls() if "lastz-testing" not in c])

    def test_untested_change_is_refused(self) -> None:
        self.commit(self.work, "bot/main.py", "v2")
        self.assertIn("hasn't passed", self.release("promote", ok=False))
        self.assert_not_promoted()

    def test_tested_change_is_merged_deployed_and_pushed(self) -> None:
        self.commit(self.work, "bot/main.py", "v2")
        self.release("test")
        self.release("pass", "help and reports")
        self.release("promote")
        self.assertEqual((self.main / "bot/main.py").read_text(), "v2")
        self.assertEqual(self.compose_calls()[-1],
                         f"{self.main}|compose up -d --build --force-recreate")
        self.assertEqual(self.git(self.main, "rev-parse", "master"),
                         self.git(self.main, "ls-remote", "origin", "refs/heads/master").split()[0])
        self.assertIn("help and reports", self.git(self.main, "log", "-1", "--format=%B"))

    def test_commit_after_the_test_needs_a_new_test(self) -> None:
        self.commit(self.work, "bot/main.py", "v2")
        self.release("test")
        self.release("pass", "x")
        self.commit(self.work, "bot/main.py", "v3")
        self.assertIn("not this commit", self.release("pass", "x", ok=False))
        self.release("promote", ok=False)
        self.assert_not_promoted()

    def test_branch_behind_master_is_refused(self) -> None:
        self.commit(self.work, "bot/main.py", "v2")
        self.release("test")
        self.release("pass", "x")
        self.commit(self.main, "bot/other.py", "other session")
        self.assertIn("missing commits from master", self.release("promote", ok=False))
        self.assert_not_promoted()

    def test_docs_only_change_skips_testing_bot_and_deploy(self) -> None:
        self.commit(self.work, "docs/x.md", "hi")
        self.release("promote")
        self.assertTrue((self.main / "docs/x.md").exists())
        self.assertEqual(self.compose_calls(), [])

    def test_untested_override_is_recorded(self) -> None:
        self.commit(self.work, "bot/main.py", "v2")
        self.release("promote", "--untested", ok=False)
        self.release("promote", "--untested", "urgent fix")
        self.assertIn("NOT tested on the testing bot: urgent fix",
                      self.git(self.main, "log", "-1", "--format=%B"))

    def test_failing_suite_stops_the_merge(self) -> None:
        self.commit(self.work, "bot/main.py", "v2")
        (self.tmp / "fake/tests-fail").touch()
        self.release("promote", "--untested", "x", ok=False)
        self.assert_not_promoted()

    def test_unhealthy_production_is_not_pushed(self) -> None:
        self.commit(self.work, "bot/main.py", "v2")
        (self.tmp / "fake/sick").touch()
        self.assertIn("Roll back", self.release("promote", "--untested", "x", ok=False))
        self.assertNotEqual(self.git(self.main, "rev-parse", "master"),
                            self.git(self.main, "rev-parse", "origin/master"))
        self.assertFalse((self.main / ".git/promote.lock").exists())

    def test_running_test_of_another_branch_is_not_replaced(self) -> None:
        self.release("test")
        (self.tmp / "fake/lastz.branch").write_text("other\n")
        self.assertIn("running 'other'", self.release("test", ok=False))
        self.release("test", "--take-over")

    def test_production_settings_are_refused(self) -> None:
        for key, value in (("DISCORD_TOKEN", "prod"), ("BOT_DATA_DIR", "/prod/data"),
                           ("BOT_INSTANCE", "production"), ("DEV_GUILD_ID", "")):
            with self.subTest(key):
                self.write_testing_env(**{key: value})
                self.release("test", ok=False)
        self.assertEqual(self.compose_calls(), [])


if __name__ == "__main__":
    unittest.main()
