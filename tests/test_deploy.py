import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


DEPLOY_SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "deploy.sh"

# All Docker operations use disposable files. This executable cannot reach a daemon.
FAKE_DOCKER = r'''#!/usr/bin/python3
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

root = Path(os.environ["DEPLOY_TEST_ROOT"])
args = sys.argv[1:]
with (root / "docker_calls.jsonl").open("a") as calls:
    calls.write(json.dumps(args) + "\n")
state_file = root / "docker_state.json"
state = json.loads(state_file.read_text())
failure = os.environ.get("DEPLOY_TEST_FAILURE")
if args[:2] == ["compose", "config"]:
    sys.exit(1 if failure == "config" else 0)
elif args[:2] == ["compose", "build"]:
    sys.exit(1 if failure == "build" else 0)
elif args[:2] == ["compose", "ps"]:
    print(state["active"])
elif args[0] == "exec":
    assert args[1:4] == ["old", "/app/.venv/bin/python", "-c"], args
    data = root / "home/projects/picklePickUp/data"
    env = os.environ.copy()
    database = root / "outside.sqlite3" if failure == "database_path" else data / "pickup.sqlite3"
    env["PICKUP_DB"] = str(database)
    result = subprocess.run([sys.executable, "-c", args[4], str(data)], env=env)
    sys.exit(result.returncode)
elif args[0] == "stop":
    state["old_running"] = False
elif args[0] == "cp":
    assert not state["old_running"], "Data must be copied after stopping the writer"
    assert args[1] == "old:/app/data/.", args
    if failure == "backup":
        sys.exit(1)
    shutil.copytree(root / "home/projects/picklePickUp/data", args[2], dirs_exist_ok=True)
elif args[0] == "start":
    assert args[1] == "old", args
    state["old_running"] = True
elif args[:2] == ["compose", "up"]:
    assert not state["old_running"], "Do not run two polling processes"
    assert any((root / "home/backups/picklePickUp").glob("*/pickup.sqlite3")), "Backup is required"
    if failure == "up":
        sys.exit(1)
    state["active"] = "new"
elif args[0] == "inspect":
    assert args[-1] == "new", args
    print("true 1" if failure == "restart" else "true 0")
elif args[0] == "logs":
    assert args[-1] == "new", args
    if failure == "polling":
        print("Sensitive diagnostic details must stay on the server")
    else:
        print("INFO aiogram.dispatcher: Run polling for bot @TestBot")
else:
    raise AssertionError(args)
state_file.write_text(json.dumps(state))
'''


@unittest.skipUnless(sys.platform == "linux", "Deployment scripts target Ubuntu")
class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.home = self.root / "home"
        self.repo = self.home / "projects" / "picklePickUp"
        self.repo.parent.mkdir(parents=True)
        self.remote = self.root / "remote.git"
        self.author = self.root / "author"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "DEPLOY_TEST_ROOT": str(self.root),
        }
        self.git("init", "--bare", "--object-format=sha256", str(self.remote))
        self.git("init", "--initial-branch=main", "--object-format=sha256", str(self.author))
        self.git("config", "user.name", "Deployment test", cwd=self.author)
        self.git("config", "user.email", "deploy@example.invalid", cwd=self.author)
        (self.author / ".gitignore").write_text(".env\ndata/\n")
        (self.author / "version.txt").write_text("old")
        self.git("add", ".", cwd=self.author)
        self.git("commit", "-m", "Initial version", cwd=self.author)
        self.git("remote", "add", "origin", str(self.remote), cwd=self.author)
        self.git("push", "origin", "main", cwd=self.author)
        self.git("clone", "--branch", "main", str(self.remote), str(self.repo))
        self.old_commit = self.git("rev-parse", "HEAD", cwd=self.repo)
        (self.author / "version.txt").write_text("new")
        self.git("commit", "-am", "New version", cwd=self.author)
        self.git("push", "origin", "main", cwd=self.author)
        self.commit = self.git("rev-parse", "HEAD", cwd=self.author)

        # An inert .env is ignored by Git and never loaded by the shell script.
        (self.repo / ".env").write_text("BOT_TOKEN=inert-test-token\n")
        data = self.repo / "data"
        data.mkdir()
        with sqlite3.connect(data / "pickup.sqlite3") as connection:
            connection.execute("CREATE TABLE sample(value TEXT)")
            connection.execute("INSERT INTO sample VALUES ('saved game')")
        (data / "journal.fixture").write_text("All data files must be preserved")
        (self.root / "docker_state.json").write_text(json.dumps({"active": "old", "old_running": True}))
        (self.bin / "docker").write_text(FAKE_DOCKER)
        (self.bin / "docker").chmod(0o700)
        (self.bin / "sleep").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "sleep").chmod(0o700)

    def git(self, *arguments, cwd=None):
        result = subprocess.run(
            ["/usr/bin/git", *arguments], cwd=cwd or self.root, env=self.env,
            check=True, capture_output=True, text=True, timeout=10,
        )
        return result.stdout.strip()

    def deploy(self, *, commit=None, failure=None):
        env = self.env.copy()
        if failure:
            env["DEPLOY_TEST_FAILURE"] = failure
        return subprocess.run(
            ["/bin/bash", str(DEPLOY_SCRIPT), commit or self.commit], cwd=self.root,
            env=env, capture_output=True, text=True, timeout=10,
        )

    def docker_calls(self):
        path = self.root / "docker_calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_success_deploys_tested_commit_after_consistent_backup(self):
        result = self.deploy()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.repo), self.commit)
        backup, = (self.home / "backups/picklePickUp").iterdir()
        with sqlite3.connect(backup / "pickup.sqlite3") as connection:
            self.assertEqual(connection.execute("SELECT value FROM sample").fetchall(), [("saved game",)])
        self.assertEqual((backup / "journal.fixture").read_text(), "All data files must be preserved")
        self.assertEqual((self.repo / ".env").read_text(), "BOT_TOKEN=inert-test-token\n")
        calls = self.docker_calls()
        self.assertLess(calls.index(["compose", "build", "bot"]), calls.index(["stop", "old"]))
        self.assertIn(["compose", "up", "--detach", "--no-deps", "--no-build", "--force-recreate", "bot"], calls)
        self.assertIn("polling startup confirmed", result.stdout)

    def test_old_run_cannot_deploy_after_main_has_advanced(self):
        result = self.deploy(commit=self.old_commit)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Skipping an outdated run", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.repo), self.old_commit)
        self.assertEqual(self.docker_calls(), [])

    def test_invalid_commit_is_rejected_before_any_changes(self):
        result = self.deploy(commit="main; exit 0")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.docker_calls(), [])

    def test_local_changes_and_drafts_are_preserved(self):
        for path in ("version.txt", "draft.txt"):
            with self.subTest(path=path):
                (self.repo / path).write_text("user draft")
                result = self.deploy()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((self.repo / path).read_text(), "user draft")
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.repo), self.old_commit)
                self.assertEqual(self.docker_calls(), [])
                if path == "version.txt":
                    (self.repo / path).write_text("old")

    def test_wrong_branch_is_rejected(self):
        self.git("switch", "-c", "local-work", cwd=self.repo)
        result = self.deploy()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.docker_calls(), [])

    def test_concurrent_deployment_is_rejected_before_any_changes(self):
        import fcntl

        with (self.home / ".pickle-pickup-deploy.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.deploy()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Another deployment is already running", result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.repo), self.old_commit)
        self.assertEqual(self.docker_calls(), [])

    def test_divergent_server_commit_is_preserved(self):
        self.git("config", "user.name", "Server user", cwd=self.repo)
        self.git("config", "user.email", "server@example.invalid", cwd=self.repo)
        (self.repo / "local.txt").write_text("local work")
        self.git("add", "local.txt", cwd=self.repo)
        self.git("commit", "-m", "Local change", cwd=self.repo)
        local_commit = self.git("rev-parse", "HEAD", cwd=self.repo)
        result = self.deploy()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.repo), local_commit)
        self.assertEqual((self.repo / "local.txt").read_text(), "local work")
        self.assertEqual(self.docker_calls(), [])

    def test_configuration_and_build_failures_leave_old_bot_running(self):
        for failure in ("config", "build"):
            with self.subTest(failure=failure):
                result = self.deploy(failure=failure)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(["stop", "old"], self.docker_calls())
                state = json.loads((self.root / "docker_state.json").read_text())
                self.assertTrue(state["old_running"])

    def test_database_outside_persisted_data_is_rejected_before_stopping_bot(self):
        result = self.deploy(failure="database_path")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Expected the existing SQLite database under /app/data", result.stderr)
        self.assertNotIn(["stop", "old"], self.docker_calls())

    def test_backup_failure_restarts_old_container_without_starting_new_version(self):
        result = self.deploy(failure="backup")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(["start", "old"], self.docker_calls())
        self.assertFalse(any(call[:2] == ["compose", "up"] for call in self.docker_calls()))
        state = json.loads((self.root / "docker_state.json").read_text())
        self.assertTrue(state["old_running"])

    def test_failed_replacement_does_not_automatically_roll_back_schema_or_data(self):
        result = self.deploy(failure="up")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(["start", "old"], self.docker_calls())
        self.assertTrue(any((self.home / "backups/picklePickUp").glob("*/pickup.sqlite3")))

    def test_restarted_process_is_not_reported_as_success(self):
        result = self.deploy(failure="restart")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Bot exited or restarted", result.stderr)

    def test_missing_polling_start_fails_without_printing_application_logs(self):
        result = self.deploy(failure="polling")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not confirmed within 60 seconds", result.stderr)
        self.assertNotIn("Sensitive diagnostic details", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
