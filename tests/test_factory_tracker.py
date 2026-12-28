"""Integration tests for factory_tracker.py and ./otter item on hermetic Git repos."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import factory
from factory import git


class FactoryTrackerTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.factory = self.root / "Factory"
        self.factory.mkdir()
        for file in ("otter", "factory.py", "factory_tracker.py", "landing.py", ".gitignore"):
            shutil.copy(factory.ROOT / file, self.factory)
        shutil.copytree(factory.ROOT / "tracker", self.factory / "tracker")
        self.store = self.factory / ".workdirectories"
        self.client = self.root / "Client"
        self.server = self.root / "Server"

        env = patch.dict(
            os.environ,
            {
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_AUTHOR_NAME": "Tester",
                "GIT_COMMITTER_NAME": "Tester",
                "GIT_AUTHOR_EMAIL": "tester@example.org",
                "GIT_COMMITTER_EMAIL": "tester@example.org",
            },
        )
        env.start()
        self.addCleanup(env.stop)

        git(self.factory, "init", "-b", "main")
        factory_remote = self.root / "Factory.git"
        git(self.factory, "init", "--bare", "-b", "main", factory_remote)
        git(self.factory, "remote", "add", "origin", factory_remote)
        git(self.factory, "add", ".")
        git(self.factory, "commit", "-m", "initial factory")
        git(self.factory, "push", "origin", "main")

        for path in (self.client, self.server):
            path.mkdir()
            remote = self.root / f"{path.name}.git"
            git(path, "init", "--bare", "-b", "main", remote)
            git(path, "init", "-b", "main")
            git(path, "remote", "add", "origin", remote)
            (path / ".gitignore").write_text("ignored/\n")
            (path / "code").write_text("original\n")
            git(path, "add", ".")
            git(path, "commit", "-m", "initial")
            git(path, "push", "origin", "main")

    def run_otter(self, *args: str, expected_rc: int = 0, cwd: Path | None = None, cli: Path | None = None) -> tuple[int, str, str]:
        exe = cli or (self.factory / "otter")
        proc = subprocess.run(
            [str(exe), *args],
            cwd=cwd or self.factory,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, expected_rc, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertNotIn("Traceback", proc.stderr)
        return proc.returncode, proc.stdout, proc.stderr

    def run_json(self, *args: str, expected_rc: int = 0, cli: Path | None = None) -> dict:
        _, out, _ = self.run_otter(*args, expected_rc=expected_rc, cli=cli)
        return json.loads(out)

    def test_auto_seeds_projects_and_survival_across_lifecycle(self) -> None:
        projects = self.run_json("item", "project", "list")["projects"]
        slugs = {p["slug"] for p in projects}
        self.assertTrue({"Factory", "Client", "Server", "OtterHolt", "workspace"}.issubset(slugs))

        # Hidden .tracker folder must not show up in ./otter list
        self.assertEqual(self.run_json("list")["workdirectories"], [])

        item = self.run_json(
            "item", "add",
            "--title", "Add retry backoff",
            "--kind", "bug",
            "--impact", "high",
            "--project", "Server",
            "--project", "Client",
        )["item"]
        item_id = item["id"]
        self.run_json(
            "item", "triage", item_id,
            "--priority", "p1",
            "--accept", "Retries 429 cleanly",
            "--actor", "coordinator",
        )
        self.run_json("item", "claim", item_id, "--actor", "worker:t3:w1")

        # Failed fetch rolls back worktree and leaves item unbound
        git(self.server, "remote", "set-url", "origin", self.server / "missing")
        self.run_otter("create", "demo", "Client", "Server", "--item", item_id, expected_rc=1)
        shown = self.run_json("item", "show", item_id)
        self.assertNotIn("observed_workspace", shown)
        self.assertEqual(shown["item"]["bindings"], [])

        # Restore remote and create with --item
        git(self.server, "remote", "set-url", "origin", self.root / "Server.git")
        created = self.run_json("create", "demo", "Client", "Server", "--item", item_id)
        self.assertEqual(created["boundItem"], item_id)
        brief = (self.store / "demo" / "brief.md").read_text(encoding="utf-8")
        self.assertIn(item_id, brief)
        for folder in created["project"]["trackedFolders"]:
            self.assertIn(folder["path"], brief)

        # Doctor warns about active bound workdirectory without t3_thread
        doc = self.run_json("item", "doctor")
        codes = [f["code"] for f in doc["findings"]]
        self.assertIn("bound_workdirectory_without_t3_thread", codes)

        # Dirty edit is observed live
        (self.store / "demo" / "Server" / "code").write_text("edited\n")
        ctx = self.run_json("item", "context", item_id)
        self.assertEqual(ctx["observed_workspace"]["state"], "active")
        self.assertTrue(ctx["observed_workspace"]["repos"]["Server"]["dirty"])

        # Archive auto-releases active worker claim and preserves item
        archived = self.run_json("archive", "demo")
        self.assertIn(item_id, archived["trackerItemsUpdated"])
        after_archive = self.run_json("item", "show", item_id)
        self.assertEqual(after_archive["item"]["status"], "ready")
        self.assertIsNone(after_archive["item"]["claim_owner"])
        self.assertEqual(after_archive["observed_workspace"]["state"], "archived")

        # Restore brings live observed state back to active
        self.run_json("restore", "demo")
        after_restore = self.run_json("item", "show", item_id)
        self.assertEqual(after_restore["observed_workspace"]["state"], "active")

        # Delete removes workdirectory + branches while preserving tracker item + .tracker/
        self.run_json("delete", "demo")
        self.assertFalse((self.store / "demo").exists())
        self.assertTrue((self.store / ".tracker" / "tracker.db").is_file())
        after_delete = self.run_json("item", "show", item_id)
        self.assertEqual(after_delete["observed_workspace"]["state"], "deleted")
        self.assertEqual(after_delete["item"]["title"], "Add retry backoff")

    def test_adopt_dry_run_and_idempotency(self) -> None:
        self.run_json("create", "alpha", "Client")
        self.run_json("create", "beta", "Server")
        self.run_json("archive", "beta")

        manifest_before = (self.store / "alpha" / "workdirectory.json").read_text()
        notes_before = (self.store / "alpha" / "notes.md").read_text()

        dry = self.run_json("item", "adopt", "--dry-run")
        self.assertEqual(len(dry["would_adopt"]), 2)
        self.assertEqual(self.run_json("item", "list")["items"], [])

        first = self.run_json("item", "adopt")
        self.assertEqual(len(first["adopted"]), 2)
        self.assertEqual(first["already_bound"], [])

        # Second run is 100% idempotent
        second = self.run_json("item", "adopt")
        self.assertEqual(second["adopted"], [])
        self.assertEqual(len(second["already_bound"]), 2)

        # Existing workspace metadata untouched
        self.assertEqual((self.store / "alpha" / "workdirectory.json").read_text(), manifest_before)
        self.assertEqual((self.store / "alpha" / "notes.md").read_text(), notes_before)

    def test_nested_worktree_refuses_implicit_store_but_allows_explicit_db(self) -> None:
        self.run_json("create", "self-edit", "Factory")
        nested_otter = self.store / "self-edit" / "Factory" / "otter"
        self.assertTrue((self.store / "self-edit" / "Factory" / ".git").is_file())

        err = self.run_json("item", "list", expected_rc=4, cli=nested_otter)
        self.assertEqual(err["error"], "NESTED_WORKTREE_STORE_REFUSED")
        self.assertFalse((self.store / "self-edit" / "Factory" / ".workdirectories").exists())

        sandbox_db = self.root / "sandbox.db"
        ok = self.run_json("item", "--db", str(sandbox_db), "list", expected_rc=0, cli=nested_otter)
        self.assertTrue(ok["ok"])
        self.assertTrue(sandbox_db.is_file())


if __name__ == "__main__":
    unittest.main()
