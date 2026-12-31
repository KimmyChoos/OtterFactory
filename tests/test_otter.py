"""Exercise real local Git repositories without touching the user's account."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import factory
import landing
from factory import git


class Workspace(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.factory = root / "Factory"
        self.factory.mkdir()
        for file in ["otter", "factory.py", "factory_tracker.py", "landing.py", ".gitignore"]:
            shutil.copy(factory.ROOT / file, self.factory)
        shutil.copytree(factory.ROOT / "tracker", self.factory / "tracker")
        self.store = self.factory / ".workdirectories"
        self.task = self.store / "demo"
        self.client, self.server = root / "Client", root / "Server"
        self.tree = self.task / "Client"
        self.branch = "otter/demo"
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
        for path in [self.client, self.server]:
            path.mkdir()
            remote = root / f"{path.name}.git"
            git(path, "init", "--bare", "-b", "main", remote)
            git(path, "init", "-b", "main")
            git(path, "remote", "add", "origin", remote)
            (path / ".gitignore").write_text("ignored/\n")
            (path / "code").write_text("original\n")
            (path / "deleted").write_text("old\n")
            git(path, "add", ".")
            git(path, "commit", "-m", "initial")
            git(path, "push", "origin", "main")

    def run_cli(self, *args, fail=False):
        p = subprocess.run(
            [self.factory / "otter", *args],
            cwd=self.factory,
            capture_output=True,
            text=True,
            check=False,
        )
        if fail:
            self.assertNotEqual(p.returncode, 0)
            self.assertNotIn("Traceback", p.stderr)
            return p.stderr
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def advance_main(self, repo):
        git(repo, "commit", "--allow-empty", "-m", "new upstream")
        git(repo, "push", "origin", "main")
        sha = git(repo, "rev-parse", "HEAD")
        # Deliberately stale tracking ref and local main in the primary checkout.
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD~1")
        git(repo, "reset", "--hard", "HEAD~1")
        return sha


class GitHub(Workspace):
    def setUp(self):
        super().setUp()
        root = patch.object(factory, "ROOT", self.factory)
        root.start()
        self.addCleanup(root.stop)

    def test_standard_urls_and_pinned_ssh_host(self):
        repo = "Example-Org/Client"
        for url in (
            f"git@github.com:{repo}.git", f"ssh://git@github.com/{repo}",
            f"https://github.com/{repo}", f"https://github.com/{repo}.git",
        ):
            git(self.client, "remote", "set-url", "origin", url)
            self.assertEqual(factory.origin(self.client), repo)
        git(self.client, "remote", "set-url", "origin", f"git@gh-dev:{repo}.git")
        with self.assertRaisesRegex(ValueError, "otter.sshHost"):
            factory.origin(self.client)
        git(self.factory, "config", "--local", "otter.sshHost", "gh-dev")
        self.assertEqual(factory.origin(self.client), repo)
        for url in (f"git@github.com:{repo}.git", f"https://github.com/{repo}", f"git@gh-dev2:{repo}"):
            git(self.client, "remote", "set-url", "origin", url)
            with self.assertRaisesRegex(ValueError, "otter.sshHost"):
                factory.origin(self.client)

    def test_reject_untrusted_or_ambiguous_urls(self):
        for url in (
            "https://github.com.example.org/team/Client", "https://user@github.com/team/Client",
            "https://github.com/team/Client/other", "https://github.com/team/..",
            "git@github.com:team/Client?ref=main", "git@githubXcom:team/Client",
            "http://github.com/team/Client", "ssh://other@github.com/team/Client",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                factory.remote_id(url, None)
        git(self.client, "remote", "set-url", "origin", "https://github.com/team/Client")
        git(self.client, "remote", "set-url", "--push", "origin", "git@github.com:team/client.git")
        with self.assertRaisesRegex(ValueError, "fetch and push"):
            factory.origin(self.client)
        git(self.client, "remote", "set-url", "--push", "--add", "origin", "git@github.com:team/Client")
        with self.assertRaisesRegex(ValueError, "single origin"):
            factory.origin(self.client)

    def github_task(self):
        # Simulate a GitHub-backed task without fetching from the network.
        self.run_cli("create", "demo", "Client")
        manifest = self.task / factory.MANIFEST
        data = json.loads(manifest.read_text())
        data["repos"]["Client"]["origin"] = "team/Client"
        manifest.write_text(json.dumps(data))
        git(self.client, "remote", "set-url", "origin", "git@github.com:team/Client.git")

    def test_changed_origin_blocks_archive_and_landing(self):
        self.github_task()
        git(self.client, "remote", "set-url", "origin", "git@github.com:another/Client.git")
        for command in ("archive", "identity", "preflight"):
            self.assertIn("remote changed", self.run_cli(command, "demo", fail=True))
        self.assertTrue(self.tree.exists())

    def test_worktree_push_override_blocks_landing(self):
        self.run_cli("create", "demo", "Client")
        git(self.client, "config", "extensions.worktreeConfig", "true")
        git(self.tree, "config", "--worktree", "remote.origin.pushurl", "git@github.com:other/Client")
        self.assertIn("fetch and push", self.run_cli("identity", "demo", fail=True))

    def test_login_selection_and_verification(self):
        self.github_task()
        gh = self.factory / "gh"
        gh.write_text("""#!/bin/sh
set -eu
test "$GH_HOST" = github.com
test -z "${GITHUB_TOKEN-}${GH_REPO-}"
case "$*" in
    "auth status --hostname github.com --json hosts")
        test -z "${GH_TOKEN-}"
        echo "$ACCOUNTS" ;;
    "auth token --hostname github.com --user $EXPECTED")
        test -z "${GH_TOKEN-}"
        echo "$CREDENTIAL" ;;
    "api user --jq .login")
        test "$GH_TOKEN" = fake-credential
        echo "$LOGIN" ;;
    "api repos/team/Client --jq .full_name")
        test "$GH_TOKEN" = fake-credential
        echo "$CANONICAL" ;;
    *) exit 42 ;;
esac
""")
        gh.chmod(0o700)
        os.environ.update(
            PATH=f"{self.factory}:{os.environ['PATH']}", GH_HOST="elsewhere",
            GH_TOKEN="ambient", GITHUB_TOKEN="ambient", GH_REPO="another/repo",
            CREDENTIAL="fake-credential", EXPECTED="alice", LOGIN="alice", CANONICAL="team/Client",
        )

        def accounts(*logins):
            entries = [{"login": name, "state": "success"} for name in logins]
            os.environ["ACCOUNTS"] = json.dumps({"hosts": {"github.com": entries}})

        accounts()
        self.assertIn("No github.com login", self.run_cli("identity", "demo", fail=True))
        accounts("alice")
        result = self.run_cli("identity", "demo")
        self.assertEqual(result, {"login": "alice", "origins": {"Client": "team/Client"}})
        accounts("alice", "alice2")
        self.assertIn("otter.githubUser", self.run_cli("identity", "demo", fail=True))
        git(self.factory, "config", "--local", "otter.githubUser", "alice2")
        os.environ["EXPECTED"] = "alice2"
        error = self.run_cli("preflight", "demo", fail=True)
        self.assertIn("Unexpected GitHub account", error)
        self.assertNotIn("fake-credential", error)
        os.environ["LOGIN"] = "alice2"
        self.assertEqual(self.run_cli("identity", "demo")["login"], "alice2")
        os.environ["CANONICAL"] = "new-team/Client"
        self.assertIn("differs from the saved origin", self.run_cli("identity", "demo", fail=True))
        os.environ["CREDENTIAL"] = ""
        self.assertIn("unavailable", self.run_cli("identity", "demo", fail=True))


class Lifecycle(Workspace):
    def test_launch_brief_is_local_and_survives_follow_up(self):
        created = self.run_cli("create", "demo", "Client")
        brief = self.task / "brief.md"
        template = brief.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^## (.+)$", template, re.M), [
            "Original request", "Additional context", "Coordinator interpretation",
            "Assumptions", "Repositories", "Expected outcome", "Operating instructions",
        ])
        for heading in ("Coordinator interpretation", "Assumptions"):
            self.assertIn(f"## {heading}\n\nNone\n\n", template)
        self.assertIn(created["project"]["workspaceRoot"], template)
        self.assertIn(created["project"]["trackedFolders"][0]["path"], template)
        self.assertIn("Read-only references", template)
        self.assertNotIn("Tracked item", template)
        self.assertIn("(brief.md)", (self.task / "AGENTS.md").read_text())
        git(self.factory, "check-ignore", brief)

        request = "Keep “My Settings” as-is.\n\n```\n  preserve whitespace\n```"
        handoff = template.replace("[Paste the user's exact request here]", request)
        self.assertIn(request, handoff)
        brief.write_text(handoff, encoding="utf-8")
        self.run_cli("add", "demo", "Server")
        self.assertEqual(brief.read_bytes(), handoff.encode())
        self.run_cli("archive", "demo")
        self.assertEqual(brief.read_bytes(), handoff.encode())
        self.run_cli("restore", "demo")
        self.assertEqual(brief.read_bytes(), handoff.encode())

    def test_brief_name_reserved_before_creating_worktrees(self):
        error = self.run_cli("create", "demo", "Client", "BRIEF.md", fail=True)
        self.assertIn("reserved", error)
        self.assertFalse(self.task.exists())
        self.assertEqual(git(self.client, "branch", "--list", self.branch), "")

    def test_skills_reachable_from_factory_and_new_task(self):
        skills = (
            Path(".agents/skills/ui-visual-evidence/SKILL.md"),
            Path(".agents/skills/ios-testflight/SKILL.md"),
            Path(".agents/skills/task-tracker/SKILL.md"),
        )
        for rel in skills:
            target = self.factory / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(factory.ROOT / rel, target)
        shutil.copy(factory.ROOT / "AGENTS.md", self.factory)
        self.run_cli("create", "demo", "Client")
        for folder in (self.factory, self.task):
            instructions = (folder / "AGENTS.md").read_text()
            links = re.findall(r"\]\(([^)]+/SKILL\.md)\)", instructions)
            resolved = [(folder / link).resolve() for link in links]
            for rel in skills:
                with self.subTest(folder=folder, skill=str(rel)):
                    self.assertIn(self.factory / rel, resolved)

    def test_ios_testflight_helper_builds_manual_export_options(self):
        import importlib.util
        import plistlib

        helper_path = factory.ROOT / ".agents/skills/ios-testflight/export_upload.py"
        spec = importlib.util.spec_from_file_location("export_upload", helper_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        archive = self.factory / "Demo.xcarchive"
        archive.mkdir()
        (archive / "Info.plist").write_bytes(
            plistlib.dumps({"ApplicationProperties": {"CFBundleIdentifier": "com.example.Demo"}})
        )
        self.assertEqual(module.read_archive_bundle_id(archive), "com.example.Demo")

        env_file = self.factory / "api-key.env"
        env_file.write_text(
            "ASC_KEY_ID=test\nASC_ISSUER_ID=test\nASC_KEY_PATH=test\n"
            "ASC_KEYCHAIN_PATH=test\nASC_KEYCHAIN_PASS=test\n"
        )
        args = [str(archive), "--env-file", str(env_file), "--dry-run"]
        with ExitStack() as stack:
            unlock = stack.enter_context(patch.object(module, "unlock_signing_keychain"))
            stack.enter_context(patch.object(module, "make_jwt"))
            stack.enter_context(patch.object(module, "ensure_appstore_profile", return_value="test"))
            run = stack.enter_context(patch.object(subprocess, "run"))
            stack.enter_context(patch("sys.stderr"))
            with self.assertRaises(SystemExit):
                module.main(args)
            unlock.assert_not_called()
            props = {"CFBundleIdentifier": "com.example.Demo", "Team": ""}
            info = {"ApplicationProperties": props, "SchemeName": "Demo"}
            (archive / "Info.plist").write_bytes(plistlib.dumps(info))
            (self.factory / "workdirectory.json").write_text("{}")
            (self.factory / "Demo/Demo.xcodeproj").mkdir(parents=True)
            run.return_value.returncode = 0
            targets = [{"buildSettings": {"PRODUCT_BUNDLE_IDENTIFIER": "other",
                                         "DEVELOPMENT_TEAM": "OTHER12345"}}]
            run.return_value.stdout = json.dumps(targets)
            with self.assertRaises(SystemExit):
                module.main(args)
            unlock.assert_not_called()
            targets.append({"buildSettings": {"PRODUCT_BUNDLE_IDENTIFIER": "com.example.Demo",
                                               "DEVELOPMENT_TEAM": "AUTO123456"}})
            run.return_value.stdout = json.dumps(targets)
            self.assertEqual(module.main(args), 0)
            written = plistlib.loads((self.factory / "Demo-ExportOptions.plist").read_bytes())
            self.assertEqual(written["teamID"], "AUTO123456")
            targets[0]["buildSettings"]["PRODUCT_BUNDLE_IDENTIFIER"] = "com.example.Demo"
            run.return_value.stdout = json.dumps(targets)
            with self.assertRaises(SystemExit):
                module.main(args)
            props["Team"] = "ARCH123456"
            (archive / "Info.plist").write_bytes(plistlib.dumps(info))
            self.assertEqual(module.detect_team(archive, "com.example.Demo"), "ARCH123456")
            env_file.write_text(env_file.read_text() + "ASC_TEAM_ID=TEAM123456\n")
            for flags, team in [([], "TEAM123456"), (["--team-id", "TEAM654321"], "TEAM654321")]:
                self.assertEqual(module.main(args + flags), 0)
                written = plistlib.loads((self.factory / "Demo-ExportOptions.plist").read_bytes())
                self.assertEqual(written["teamID"], team)

        for dry_run, expected_dest in ((False, "upload"), (True, "export")):
            opts = plistlib.loads(
                module.build_export_options(
                    "com.example.Demo",
                    "OtterFactory AppStore com.example.Demo",
                    "TEAM123",
                    dry_run=dry_run,
                )
            )
            self.assertEqual(
                opts,
                {
                    "destination": expected_dest,
                    "method": "app-store-connect",
                    "signingStyle": "manual",
                    "signingCertificate": "Apple Distribution",
                    "teamID": "TEAM123",
                    "provisioningProfiles": {
                        "com.example.Demo": "OtterFactory AppStore com.example.Demo"
                    },
                },
            )

    def test_latest_on_create_and_add(self):
        sha = self.advance_main(self.client)
        (self.client / "code").write_text("local edit")
        self.run_cli("create", "demo", "Client")
        self.assertEqual(git(self.tree, "rev-parse", "HEAD"), sha)
        self.assertEqual((self.client / "code").read_text(), "local edit")
        self.assertEqual((self.tree / "code").read_text(), "original\n")
        sha = self.advance_main(self.server)
        result = self.run_cli("add", "demo", "Server")
        self.assertEqual(git(self.task / "Server", "rev-parse", "HEAD"), sha)
        self.assertEqual(len(result["project"]["trackedFolders"]), 2)
        self.assertEqual(result["project"]["workspaceRoot"], str(self.task))
        self.assertEqual(self.run_cli("list")["workdirectories"][0]["name"], "demo")
        git(self.factory, "check-ignore", self.task / "workdirectory.json")

    def test_no_fallback_when_fetch_fails(self):
        git(self.server, "remote", "set-url", "origin", self.server / "missing")
        self.run_cli("create", "demo", "Client", "Server", fail=True)
        self.assertFalse(self.task.exists())
        self.assertEqual(git(self.client, "branch", "--list", self.branch), "")

    def test_branch_collision_rolls_back_only_new_worktrees(self):
        git(self.server, "branch", self.branch)
        self.run_cli("create", "demo", "Client", "Server", fail=True)
        self.assertFalse(self.task.exists())
        self.assertEqual(git(self.client, "branch", "--list", self.branch), "")
        self.assertEqual(git(self.server, "branch", "--list", self.branch), self.branch)

    def test_archives_and_restores_every_kind_of_change(self):
        self.run_cli("create", "demo", "Client", "Server")
        (self.task / "notes.md").write_text("thread notes")
        (self.task / "artifacts" / "file").write_bytes(b"shared")
        git(self.tree, "commit", "--allow-empty", "-m", "task work")
        tip = git(self.tree, "rev-parse", "HEAD")
        (self.tree / "code").write_text("staged")
        (self.tree / "binary").write_bytes(b"abc\0def")
        git(self.tree, "add", "code", "binary")
        (self.tree / "code").write_text("worktree")
        (self.tree / "deleted").unlink()
        (self.tree / "new file").write_text("untracked")
        (self.tree / "ignored").mkdir()
        (self.tree / "ignored" / ".local").write_bytes(b"ignored")
        (self.tree / "link").symlink_to("code")
        before = git(self.tree, "status", "--porcelain", "--ignored")
        result = self.run_cli("archive", "demo")
        self.assertFalse(self.tree.exists())
        self.assertFalse((self.task / "Server").exists())
        self.assertEqual(result["state"], "archived")
        self.assertEqual(git(self.client, "rev-parse", self.branch), tip)
        self.assertNotIn(str(self.task), git(self.client, "worktree", "list"))
        self.assertEqual((self.task / "notes.md").read_text(), "thread notes")
        self.assertEqual((self.task / "artifacts" / "file").read_bytes(), b"shared")
        self.advance_main(self.server)
        self.run_cli("restore", "demo")
        self.assertEqual(git(self.tree, "rev-parse", "HEAD"), tip)
        self.assertEqual(git(self.tree, "status", "--porcelain", "--ignored"), before)
        self.assertEqual(git(self.tree, "show", ":code"), "staged")
        self.assertEqual(git(self.tree, "show", ":binary", binary=True), b"abc\0def")
        self.assertEqual((self.tree / "code").read_text(), "worktree")
        self.assertEqual((self.tree / "new file").read_text(), "untracked")
        self.assertEqual((self.tree / "ignored" / ".local").read_bytes(), b"ignored")
        self.assertTrue((self.tree / "link").is_symlink())
        self.assertFalse((self.tree / "deleted").exists())
        self.assertFalse((self.task / ".archive").exists())
        self.run_cli("delete", "demo")
        self.assertFalse(self.task.exists())
        self.assertEqual(git(self.client, "branch", "--list", self.branch), "")
        self.assertEqual(git(self.client, "branch", "--show-current"), "main")

    def test_ignored_only_files_survive(self):
        self.run_cli("create", "demo", "Client")
        (self.tree / "ignored").mkdir()
        (self.tree / "ignored" / "file").write_bytes(b"data")
        self.run_cli("archive", "demo")
        self.run_cli("restore", "demo")
        self.assertEqual((self.tree / "ignored" / "file").read_bytes(), b"data")

    def test_foreign_checkout_and_symlink_are_never_removed(self):
        self.run_cli("create", "../other", "Client", fail=True)
        self.run_cli("create", "demo", "Client", "Server")
        git(self.task / "Server", "switch", "-c", "different")
        self.run_cli("delete", "demo", fail=True)
        self.assertTrue(self.tree.exists())
        (self.store / "alias").symlink_to(self.task)
        self.run_cli("delete", "alias", fail=True)
        self.assertTrue(self.tree.exists())

    def test_failed_restore_keeps_snapshot(self):
        self.run_cli("create", "demo", "Client", "Server")
        (self.task / "Server" / "code").write_text("valuable")
        self.run_cli("archive", "demo")
        git(self.server, "branch", "-f", self.branch, self.advance_main(self.server))
        self.run_cli("restore", "demo", fail=True)
        self.assertEqual(self.run_cli("status", "demo")["state"], "archived")
        self.assertFalse(self.tree.exists())
        self.assertTrue((self.task / ".archive" / "Server.tar.gz").exists())


class Landing(Workspace):
    def setUp(self):
        super().setUp()
        for mock in (
            patch.object(factory, "ROOT", self.factory),
            patch.object(factory, "STORE", self.store),
            patch.object(factory, "origin", lambda path: f"example/{path.name}"),
            patch.object(landing, "github_env", return_value=("dev", {})),
            patch.object(landing, "github_repo", lambda env, origin: origin),
            patch.object(
                landing,
                "pull_requests",
                lambda env, origin, branch: self.prs.get((origin, branch), []),
            ),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        self.prs = {}
        factory.ensure_store()
        self.work = factory.Task("demo", create=True)
        self.work.add(["Client", "Server"])
        self.work.depends_on = {"Client": ["Server"]}
        self.first = self.publish("Client")
        self.second = self.publish("Server")

    def publish(self, name, layer=""):
        tree = self.task / name
        base = "main" if not layer else self.branch
        branch = self.branch + layer
        if layer:
            git(tree, "switch", "-c", branch)
        git(tree, "commit", "--allow-empty", "-m", "task")
        git(tree, "push", "origin", branch)
        pr = {
            "headRefOid": git(tree, "rev-parse", "HEAD"),
            "headRefName": branch,
            "baseRefName": base,
            "baseRefOid": git(tree, "rev-parse", base),
            "url": f"example/{name}/pull/{len(self.prs) + 1}",
            "state": "OPEN",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
            "reviewDecision": "",
            "autoMergeRequest": None,
            "statusCheckRollup": [],
        }
        self.prs[(f"example/{name}", branch)] = [pr]
        if layer:
            git(tree, "switch", self.branch)
        return pr

    def test_dependency_order_stacks_and_retarget(self):
        self.publish("Server", "--api")
        self.work.depends_on["Client"] = ["Server:api"]
        result = landing.preflight(self.work)
        self.assertTrue(result["ready"], result)
        self.assertEqual(result["order"], ["Server", "Server:api", "Client"])
        self.second["state"] = "MERGED"
        self.assertFalse(landing.preflight(self.work)["ready"])

    def test_stale_main_blocks_the_whole_set(self):
        self.advance_main(self.client)
        result = landing.preflight(self.work)
        self.assertIsNone(result["next"])
        self.assertIn("Client: missing latest origin/main", result["blockers"])

    def test_conflict_checks_and_unpublished_changes_block_all(self):
        self.first["mergeable"] = "CONFLICTING"
        self.second["statusCheckRollup"] = [{"name": "test", "conclusion": "FAILURE"}]
        result = landing.preflight(self.work)
        self.assertIsNone(result["next"])
        self.assertEqual(len(result["blockers"]), 2)
        self.first["mergeable"] = "MERGEABLE"
        self.second["statusCheckRollup"] = []
        git(self.tree, "commit", "--allow-empty", "-m", "unpublished")
        self.assertFalse(landing.preflight(self.work)["ready"])

    def test_cycle_and_missing_pr(self):
        self.work.depends_on["Server"] = ["Client"]
        self.assertIn("Circular PR dependencies", landing.preflight(self.work)["blockers"])
        del self.prs[("example/Server", self.branch)]
        self.assertFalse(landing.preflight(self.work)["ready"])

    def test_follow_up_after_partial_landing(self):
        self.second["state"] = "MERGED"
        self.assertEqual(landing.preflight(self.work)["next"], "Client")
        self.first["state"] = "MERGED"
        result = landing.preflight(self.work)
        self.assertTrue(result["ready"], result)
        self.assertIsNone(result["next"])
        self.assertTrue(self.tree.exists())
        self.assertTrue((self.task / "Server").exists())

    def test_unknown_mergeability_and_pending_checks(self):
        self.first["mergeable"] = "UNKNOWN"
        self.second["statusCheckRollup"] = [{"name": "test", "status": "IN_PROGRESS"}]
        result = landing.preflight(self.work)
        self.assertFalse(result["ready"])
        self.assertIsNone(result["next"])
        self.assertEqual(len(result["blockers"]), 2)
