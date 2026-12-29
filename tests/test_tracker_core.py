"""Standalone unit and multiprocess concurrency tests for tracker/ (zero Git setup)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tracker.core import TrackerEngine, TrackerError
from tracker.store import SQLiteStore


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: int) -> None:
        self.now += timedelta(**kwargs)


class TrackerCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.db_path = self.tmp / "tracker.db"
        self.clock = FakeClock(datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc))
        self.store = SQLiteStore(self.db_path)
        self.addCleanup(self.store.close)
        self.engine = TrackerEngine(self.store, clock=self.clock)
        self.engine.add_project("Client", kind="repo")
        self.engine.add_project("Server", kind="repo")
        self.engine.add_project("Docs", kind="folder")

    def run_cli(self, *args: str, expected_rc: int = 0) -> dict:
        proc = subprocess.run(
            [sys.executable, "-m", "tracker", "--db", str(self.db_path), *args],
            cwd=Path(__file__).resolve().parent.parent,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, expected_rc, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertNotIn("Traceback", proc.stderr)
        return json.loads(proc.stdout)

    def test_zero_otterfactory_imports_in_tracker_package(self) -> None:
        pkg_dir = Path(__file__).resolve().parent.parent / "tracker"
        for py in pkg_dir.glob("*.py"):
            src = py.read_text(encoding="utf-8")
            self.assertNotIn("import factory", src, py.name)
            self.assertNotIn("import landing", src, py.name)
            self.assertNotIn("from factory", src, py.name)
            self.assertNotIn("from landing", src, py.name)

    def test_inbox_intake_dedupe_and_punctuation_safety(self) -> None:
        with self.assertRaises(TrackerError) as ctx:
            self.engine.add_item(title="Bad project", kind="bug", projects=["Unknown"])
        self.assertEqual(ctx.exception.code, "UNKNOWN_PROJECT")
        self.assertEqual(ctx.exception.exit_code, 2)

        first = self.engine.add_item(
            title="Retry webhook delivery on HTTP 429: backoff-fix",
            kind="bug",
            impact="high",
            projects=["Server"],
            areas=["api"],
            tags=["Regression"],
            dedupe_key="webhook-429",
            actor="worker:t3:a",
        )["item"]
        self.assertRegex(first["id"], r"^it-[2-9a-hjkmnp-tv-z]{6}$")
        self.assertEqual(first["status"], "inbox")
        self.assertIsNone(first["priority"])
        self.assertEqual(first["tags"], ["area:api", "regression"])

        # Exact dedupe_key conflict
        with self.assertRaises(TrackerError) as ctx:
            self.engine.add_item(
                title="Completely unrelated title",
                kind="bug",
                projects=["Server"],
                dedupe_key="webhook-429",
            )
        self.assertEqual(ctx.exception.code, "DUPLICATE_CANDIDATES")
        self.assertEqual(ctx.exception.exit_code, 3)

        # Fuzzy FTS5 match with punctuation (hyphens, colons, quotes)
        with self.assertRaises(TrackerError) as ctx:
            self.engine.add_item(
                title='Webhook delivery HTTP 429 "backoff-retry"',
                kind="bug",
                projects=["Server"],
            )
        self.assertEqual(ctx.exception.code, "DUPLICATE_CANDIDATES")
        self.assertEqual(ctx.exception.details["candidates"][0]["id"], first["id"])

        # Explicit allow_duplicate succeeds
        second = self.engine.add_item(
            title="Webhook delivery HTTP 429 backoff (different endpoint)",
            kind="bug",
            projects=["Server"],
            allow_duplicate=True,
        )["item"]
        self.assertNotEqual(first["id"], second["id"])

        # Canceled item should no longer block re-intake of the same title
        canceled_target = self.engine.add_item(
            title="Prune stale cache entries nightly",
            kind="chore",
            projects=["Docs"],
        )["item"]
        self.engine.cancel_item(canceled_target["id"], reason="invalid", actor="coordinator")
        third = self.engine.add_item(
            title="Prune stale cache entries nightly",
            kind="chore",
            projects=["Docs"],
        )["item"]
        self.assertEqual(third["status"], "inbox")

    def test_role_gated_triage_and_dag_ready_frontier(self) -> None:
        base = self.engine.add_item(
            title="Add rate limit headers on API responses",
            kind="feature",
            impact="high",
            projects=["Server"],
            actor="worker:t3:1",
        )["item"]
        child = self.engine.add_item(
            title="Render retry countdown banner in client",
            kind="feature",
            impact="medium",
            projects=["Client"],
            discovered_during=base["id"],
            actor="worker:t3:1",
        )["item"]

        # Worker cannot triage or set priority
        with self.assertRaises(TrackerError) as ctx:
            self.engine.triage_item(
                base["id"], priority="p1", acceptance_criteria=["Header sent"], actor="worker:t3:1"
            )
        self.assertEqual(ctx.exception.code, "PERMISSION_DENIED")

        # Coordinator must provide >=1 acceptance criterion to move inbox -> ready
        with self.assertRaises(TrackerError) as ctx:
            self.engine.triage_item(base["id"], priority="p1", actor="coordinator")
        self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")

        self.engine.triage_item(
            base["id"],
            priority="p1",
            owner="coordinator",
            areas=["api"],
            acceptance_criteria=["Returns Retry-After header"],
            actor="coordinator",
        )
        self.engine.triage_item(
            child["id"],
            priority="p2",
            acceptance_criteria=["Countdown shows seconds left"],
            actor="coordinator",
        )

        # discovered_during does NOT block base or child
        ready_ids = [i["id"] for i in self.engine.ready_items()["items"]]
        self.assertEqual(ready_ids, [base["id"], child["id"]])

        # Adding depends_on blocks child from ready; reverse edge fails as cycle
        self.engine.link_items(child["id"], "depends_on", base["id"], actor="coordinator")
        with self.assertRaises(TrackerError) as ctx:
            self.engine.link_items(base["id"], "depends_on", child["id"], actor="coordinator")
        self.assertEqual(ctx.exception.code, "DEPENDENCY_CYCLE")

        self.assertEqual([i["id"] for i in self.engine.ready_items()["items"]], [base["id"]])

        # Closing base unlocks child automatically
        self.engine.claim_item(base["id"], actor="worker:t3:1")
        self.engine.close_item(
            base["id"], reason="verified_non_pr", evidence="unit tests green", actor="coordinator"
        )
        self.assertEqual([i["id"] for i in self.engine.ready_items()["items"]], [child["id"]])

    def test_idempotency_cas_leases_block_review_close_and_reopen(self) -> None:
        res1 = self.engine.add_item(
            title="Fix expired session spinner",
            kind="bug",
            impact="high",
            projects=["Client"],
            actor="worker:t3:a",
            request_id="req-add-1",
        )
        res2 = self.engine.add_item(
            title="Fix expired session spinner",
            kind="bug",
            impact="high",
            projects=["Client"],
            actor="worker:t3:a",
            request_id="req-add-1",
        )
        self.assertFalse(res1["replayed"])
        self.assertTrue(res2["replayed"])
        item_id = res1["item"]["id"]
        self.assertEqual(res1["item"]["id"], res2["item"]["id"])

        triaged = self.engine.triage_item(
            item_id, priority="p1", acceptance_criteria=["Redirects to sign-in"], actor="coordinator"
        )["item"]
        with self.assertRaises(TrackerError) as ctx:
            self.engine.edit_item(
                item_id, title="Stale edit", expect_version=triaged["version"] - 1, actor="coordinator"
            )
        self.assertEqual(ctx.exception.code, "VERSION_CONFLICT")
        self.assertEqual(ctx.exception.exit_code, 3)

        # Claim, idempotent self-claim refresh, heartbeat, note refresh
        claimed = self.engine.claim_item(
            item_id, actor="worker:t3:a", session="thr_a", lease="1h", request_id="req-claim-1"
        )["item"]
        self.assertEqual(claimed["status"], "in_progress")
        refreshed = self.engine.claim_item(item_id, actor="worker:t3:a", session="thr_a", lease="2h")
        self.assertTrue(refreshed["refreshed"])

        self.clock.advance(minutes=30)
        note_res = self.engine.add_note(item_id, "Reproduced 401 loop", actor="worker:t3:a")
        self.assertIsNotNone(note_res["lease_refreshed_until"])

        # Reclaim rejected while lease active; accepted once expired
        with self.assertRaises(TrackerError) as ctx:
            self.engine.reclaim_item(item_id, actor="worker:t3:b", reason="checking")
        self.assertEqual(ctx.exception.code, "ALREADY_CLAIMED")

        self.clock.advance(hours=3)
        reclaimed = self.engine.reclaim_item(
            item_id, actor="worker:t3:b", reason="lease expired 1h ago"
        )["item"]
        self.assertEqual(reclaimed["claim_owner"], "worker:t3:b")

        # Decision blocker requires --question
        with self.assertRaises(TrackerError) as ctx:
            self.engine.block_item(
                item_id, blocker_kind="decision", reason="unclear redirect", actor="worker:t3:b"
            )
        self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")

        self.engine.block_item(
            item_id,
            blocker_kind="decision",
            reason="unclear redirect",
            question="Redirect to /login or show inline modal?",
            actor="worker:t3:b",
        )
        self.engine.unblock_item(
            item_id, summary="Redirect to /login", keep_claim=True, actor="worker:t3:b"
        )

        # Bind PR -> direct close from in_progress must fail; review clears lease
        self.engine.bind_item(
            item_id,
            kind="pr",
            project="Client",
            ref="https://github.com/example-org/Client/pull/12",
            binding_key="pr:Client#12",
            actor="worker:t3:b",
        )
        with self.assertRaises(TrackerError) as ctx:
            self.engine.close_item(
                item_id, reason="verified_merged", evidence="PR #12 open", verified_by="developer", actor="worker:t3:b"
            )
        self.assertEqual(ctx.exception.code, "INVALID_TRANSITION")

        reviewed = self.engine.review_item(
            item_id, evidence="tests pass; PR #12 open", actor="worker:t3:b"
        )["item"]
        self.assertEqual(reviewed["status"], "review")
        self.assertIsNone(reviewed["claim_owner"])

        # Report distinguishes waiting review item from blocked item & shows decisions
        rep = self.engine.report(since="2026-12-27T00:00:00Z")
        self.assertEqual(len(rep["waiting"]), 1)
        self.assertEqual(len(rep["blocked"]), 0)
        self.assertEqual(rep["decisions"][0]["type"], "review_ready")
        self.assertIn("Waiting", rep["rendered_text"])

        # Worker cannot close verified_merged without mergeSha; coordinator can with evidence
        with self.assertRaises(TrackerError) as ctx:
            self.engine.close_item(
                item_id, reason="verified_merged", evidence="merged", verified_by="developer", actor="worker:t3:b"
            )
        self.assertEqual(ctx.exception.code, "PERMISSION_DENIED")

        closed = self.engine.close_item(
            item_id,
            reason="verified_merged",
            evidence="PR #12 merged as abc1234",
            meta={"mergeSha": "abc1234"},
            actor="coordinator",
        )["item"]
        self.assertEqual(closed["status"], "done")

        # Reopen preserves prior events and increments reopen_count
        reopened = self.engine.reopen_item(
            item_id, reason="regression on mobile Safari", actor="coordinator"
        )["item"]
        self.assertEqual(reopened["status"], "ready")
        self.assertEqual(reopened["reopen_count"], 1)

    def test_worker_cancel_permissions_and_handoff(self) -> None:
        own = self.engine.add_item(
            title="Fix broken anchor link in setup guide",
            kind="bug",
            projects=["Docs"],
            actor="worker:t3:x",
        )["item"]
        other = self.engine.add_item(
            title="Publish troubleshooting FAQ for auth timeouts",
            kind="improvement",
            projects=["Docs"],
            actor="worker:t3:y",
        )["item"]

        # Worker cannot cancel another actor's item or use wont_do
        with self.assertRaises(TrackerError):
            self.engine.cancel_item(other["id"], reason="invalid", actor="worker:t3:x")
        with self.assertRaises(TrackerError):
            self.engine.cancel_item(own["id"], reason="wont_do", actor="worker:t3:x")

        # Worker can cancel own inbox item as duplicate with --duplicate-of
        self.engine.cancel_item(
            own["id"], reason="duplicate", duplicate_of=other["id"], actor="worker:t3:x"
        )

        # Handoff to unassigned returns to ready
        self.engine.triage_item(
            other["id"], priority="p2", acceptance_criteria=["Doc updated"], actor="coordinator"
        )
        self.engine.claim_item(other["id"], actor="worker:t3:y")
        ho = self.engine.handoff_item(
            other["id"],
            to_actor="unassigned",
            summary="Drafted outline in notes",
            next_step="Verify CLI flags",
            actor="worker:t3:y",
        )["item"]
        self.assertEqual(ho["status"], "ready")
        self.assertIsNone(ho["claim_owner"])

    def test_eight_subprocess_concurrent_claim_race(self) -> None:
        self.run_cli("project", "add", "RaceRepo", "--kind", "repo")
        added = self.run_cli(
            "add", "--title", "Race target item", "--kind", "bug", "--project", "RaceRepo"
        )
        item_id = added["item"]["id"]
        self.run_cli(
            "triage", item_id, "--priority", "p0", "--accept", "Single winner only", "--actor", "coordinator"
        )

        cwd = Path(__file__).resolve().parent.parent
        procs = [
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "tracker",
                    "--db",
                    str(self.db_path),
                    "claim",
                    item_id,
                    "--actor",
                    f"worker:t3:p{idx}",
                    "--json",
                ],
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for idx in range(8)
        ]

        results = []
        for proc in procs:
            out, err = proc.communicate(timeout=15)
            self.assertNotIn("Traceback", err)
            results.append((proc.returncode, json.loads(out)))

        winners = [r for r in results if r[0] == 0]
        conflicts = [r for r in results if r[0] == 3]
        self.assertEqual(len(winners), 1, results)
        self.assertEqual(len(conflicts), 7, results)
        winner_actor = winners[0][1]["item"]["claim_owner"]
        for _, payload in conflicts:
            self.assertEqual(payload["error"], "ALREADY_CLAIMED")
            self.assertEqual(payload["current"]["claim_owner"], winner_actor)

    def test_backup_jsonl_roundtrip_and_doctor(self) -> None:
        item = self.engine.add_item(
            title="Backup roundtrip check", kind="chore", projects=["Docs"], actor="coordinator"
        )["item"]
        self.engine.triage_item(
            item["id"], priority="p3", acceptance_criteria=["Restores cleanly"], actor="coordinator"
        )
        backup_info = self.store.backup(self.tmp / "backups" / "snap.db")
        self.assertTrue(Path(backup_info["db"]).is_file())
        self.assertTrue(Path(backup_info["jsonl"]).is_file())

        restored_store = SQLiteStore(self.tmp / "restored.db")
        self.addCleanup(restored_store.close)
        lines = Path(backup_info["jsonl"]).read_text(encoding="utf-8").splitlines()
        counts = restored_store.import_jsonl(lines)
        self.assertEqual(counts["items"], 1)
        self.assertEqual(counts["events"], 2)

        restored_engine = TrackerEngine(restored_store, clock=self.clock)
        shown = restored_engine.show_item(item["id"])["item"]
        self.assertEqual(shown["title"], "Backup roundtrip check")
        self.assertEqual(shown["status"], "ready")
        self.assertTrue(restored_engine.doctor()["ok"])


if __name__ == "__main__":
    unittest.main()
