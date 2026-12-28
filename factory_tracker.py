"""Thin OtterFactory adapter around the standalone tracker/ package."""

from __future__ import annotations

import argparse
import fcntl
import os
import re
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import factory
from tracker.cli import dispatch as tracker_dispatch
from tracker.cli import register_subparser
from tracker.core import TrackerEngine, TrackerError, format_iso, utc_now
from tracker.store import SQLiteStore

TRACKER_DIRNAME = ".tracker"
TRACKER_DBNAME = "tracker.db"
EXTRA_PROJECTS = (("OtterHolt", "infra"), ("workspace", "workspace"))
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def is_nested_worktree(root: Optional[Path] = None) -> bool:
    base = Path(root or factory.ROOT).resolve()
    return (base / ".git").is_file() or (base.parent / factory.MANIFEST).exists()


def default_db_path(factory_root: Optional[Path] = None) -> Path:
    base = Path(factory_root or factory.ROOT).resolve()
    return base / ".workdirectories" / TRACKER_DIRNAME / TRACKER_DBNAME


def resolve_db_path(
    explicit_db: Optional[str | Path] = None,
    factory_root: Optional[Path] = None,
) -> Path:
    override = explicit_db or os.environ.get("OTTER_TRACKER_DB")
    if override:
        return Path(override).expanduser()
    base = Path(factory_root or factory.ROOT).resolve()
    if is_nested_worktree(base):
        canonical_cli = base.parent.parent.parent / "otter"
        raise TrackerError(
            "NESTED_WORKTREE_STORE_REFUSED",
            "Refusing to open or create a tracker store inside a linked OtterFactory worktree",
            exit_code=4,
            details={
                "worktree_root": str(base),
                "canonical_cli": str(canonical_cli),
                "sandbox_hint": "pass --db <path> or OTTER_TRACKER_DB for isolated draft trials",
            },
        )
    factory.ensure_store()
    tracker_dir = factory.STORE / TRACKER_DIRNAME
    if tracker_dir.is_symlink():
        raise TrackerError(
            "VALIDATION_ERROR",
            f"Refusing a redirected tracker folder: {tracker_dir}",
            exit_code=1,
        )
    tracker_dir.mkdir(mode=0o700, exist_ok=True)
    return tracker_dir / TRACKER_DBNAME


class OtterWorkspaceObserver:
    """Hydrates workdirectory bindings from live factory.Task and landing.preflight."""

    def __init__(self, factory_root: Optional[Path] = None) -> None:
        self.factory_root = Path(factory_root or factory.ROOT).resolve()
        self.store_dir = self.factory_root / ".workdirectories"

    def seed_projects(self, engine: TrackerEngine) -> None:
        parent = self.factory_root.parent
        candidates: list[tuple[str, str, Optional[str]]] = []
        if self.factory_root.is_dir() and REPO_NAME_RE.fullmatch(self.factory_root.name):
            candidates.append((self.factory_root.name, "repo", str(self.factory_root)))
        if parent.is_dir():
            for child in sorted(parent.iterdir()):
                if (
                    child == self.factory_root
                    or child.is_symlink()
                    or not child.is_dir()
                    or not REPO_NAME_RE.fullmatch(child.name)
                ):
                    continue
                if (child / ".git").is_dir():
                    candidates.append((child.name, "repo", str(child)))
        for slug, kind in EXTRA_PROJECTS:
            path = str(parent) if slug == "workspace" and parent.is_dir() else None
            candidates.append((slug, kind, path))

        for slug, kind, local_path in candidates:
            engine.add_project(slug, kind=kind, local_path=local_path, update_existing=False)

    def _observe_workdirectory(self, slug: str, check_prs: bool = False) -> dict[str, Any]:
        manifest_path = self.store_dir / slug / factory.MANIFEST
        if not manifest_path.is_file():
            return {"workdirectory": slug, "state": "deleted", "repos": {}}
        try:
            task = factory.Task(slug)
            status = task.status()
            observed: dict[str, Any] = {
                "workdirectory": slug,
                "state": status["state"],
                "branch": status["branch"],
                "dependsOn": status["dependsOn"],
                "repos": status["repos"],
            }
            if check_prs and status["state"] == "active":
                try:
                    from landing import preflight

                    observed["preflight"] = preflight(task)
                except Exception as exc:  # pragma: no cover - depends on live gh/network
                    observed["preflight_error"] = str(exc)
            return observed
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            return {"workdirectory": slug, "state": "error", "error": str(exc), "repos": {}}

    def observe_item(
        self,
        item: Mapping[str, Any],
        bindings: Sequence[Mapping[str, Any]],
        check_prs: bool = False,
    ) -> Optional[dict[str, Any]]:
        wd_bindings = [b for b in bindings if b["kind"] == "workdirectory"]
        if not wd_bindings:
            return None
        observed_list = [self._observe_workdirectory(b["ref"], check_prs=check_prs) for b in wd_bindings]
        if len(observed_list) == 1:
            return observed_list[0]
        return {"workdirectories": observed_list}

    def doctor_checks(self, engine: TrackerEngine) -> list[dict[str, Any]]:
        findings: list[dict[str, Any]] = []
        rows = engine.store.conn.execute(
            "SELECT id, status FROM items WHERE status NOT IN ('done', 'canceled')"
        ).fetchall()
        for row in rows:
            bindings = engine._fetch_bindings(engine.store.conn, row["id"])
            wd_bindings = [b for b in bindings if b["kind"] == "workdirectory"]
            if not wd_bindings:
                continue
            has_thread = any(b["kind"] == "t3_thread" for b in bindings)
            for wb in wd_bindings:
                obs = self._observe_workdirectory(wb["ref"], check_prs=False)
                if obs["state"] == "active" and row["status"] == "in_progress" and not has_thread:
                    findings.append(
                        {
                            "code": "bound_workdirectory_without_t3_thread",
                            "severity": "warning",
                            "item_id": row["id"],
                            "workdirectory": wb["ref"],
                        }
                    )
                if row["status"] == "in_progress" and obs["state"] in ("archived", "deleted"):
                    findings.append(
                        {
                            "code": "in_progress_on_inactive_workdirectory",
                            "severity": "warning",
                            "item_id": row["id"],
                            "workdirectory": wb["ref"],
                            "workspace_state": obs["state"],
                        }
                    )
        return findings


def open_engine(
    explicit_db: Optional[str | Path] = None,
    factory_root: Optional[Path] = None,
    seed: bool = True,
) -> TrackerEngine:
    db_path = resolve_db_path(explicit_db=explicit_db, factory_root=factory_root)
    observer = OtterWorkspaceObserver(factory_root=factory_root)
    store = SQLiteStore(db_path)
    engine = TrackerEngine(store, observer=observer)
    if seed:
        observer.seed_projects(engine)
    return engine


def adopt_workdirectories(
    engine: TrackerEngine,
    actor: str = "coordinator",
    dry_run: bool = False,
    only_name: Optional[str] = None,
) -> dict[str, Any]:
    store_dir = factory.STORE
    if not store_dir.is_dir():
        return {"ok": True, "dry_run": dry_run, "adopted": [], "would_adopt": [], "already_bound": []}
    lock_path = store_dir / ".lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        manifests = sorted(store_dir.glob(f"*/{factory.MANIFEST}"))
        tasks: list[factory.Task] = []
        for manifest in manifests:
            name = manifest.parent.name
            if only_name and name != only_name:
                continue
            tasks.append(factory.Task(name))

    if only_name and not tasks:
        raise TrackerError(
            "WORKDIRECTORY_NOT_FOUND",
            f"Workdirectory {only_name!r} not found",
            exit_code=2,
        )

    adopted: list[dict[str, Any]] = []
    would_adopt: list[dict[str, Any]] = []
    already_bound: list[dict[str, Any]] = []
    known_projects = {
        r["slug"]
        for r in engine.store.conn.execute("SELECT slug FROM projects WHERE active = 1").fetchall()
    }

    for task in tasks:
        binding_key = f"workdirectory:{task.name}"
        existing = engine.store.conn.execute(
            "SELECT item_id FROM item_bindings WHERE binding_key = ?", (binding_key,)
        ).fetchone()
        if existing is not None:
            already_bound.append({"workdirectory": task.name, "item_id": existing["item_id"]})
            continue

        projects = [repo for repo in task.repos if repo in known_projects]
        if not projects:
            fallback = factory.ROOT.name
            if fallback in known_projects:
                projects = [fallback]
            elif known_projects:
                projects = [sorted(known_projects)[0]]

        tags = ["area:workspace", "adopted"]
        if task.state == "archived":
            tags.append("adopted-archived")

        entry = {
            "workdirectory": task.name,
            "state": task.state,
            "projects": projects,
            "tags": tags,
        }
        if dry_run:
            would_adopt.append(entry)
            continue

        dedupe_key = f"adopt:{binding_key}"
        created = engine.add_item(
            title=f"Adopted workdirectory: {task.name}",
            kind="improvement",
            impact="medium",
            projects=projects,
            tags=tags,
            description=(
                f"Adopted from OtterFactory workdirectory '{task.name}' "
                f"(branch {task.branch}, observed state: {task.state})."
            ),
            dedupe_key=dedupe_key,
            allow_duplicate=True,
            actor=actor,
        )
        item_id = created["item"]["id"]
        engine.bind_item(
            item_id=item_id,
            kind="workdirectory",
            ref=task.name,
            binding_key=binding_key,
            meta={"adopted": True, "initial_state": task.state, "branch": task.branch},
            actor=actor,
        )
        adopted.append({**entry, "item_id": item_id})

    return {
        "ok": True,
        "dry_run": dry_run,
        "adopted": adopted,
        "would_adopt": would_adopt,
        "already_bound": already_bound,
    }


def _register_adopt(subparsers: Any, common: argparse.ArgumentParser) -> None:
    p_adopt = subparsers.add_parser(
        "adopt",
        parents=[common],
        help="Safely import existing workdirectories into inbox without modifying them",
    )
    p_adopt.add_argument("--dry-run", action="store_true")
    p_adopt.add_argument("--workdirectory", default=None)


def _handle_adopt(engine: TrackerEngine, args: argparse.Namespace) -> dict[str, Any]:
    actor = getattr(args, "actor", None) or os.environ.get("OTTER_TRACKER_ACTOR") or "coordinator"
    return adopt_workdirectories(
        engine,
        actor=actor,
        dry_run=args.dry_run,
        only_name=args.workdirectory,
    )


def _context_provider(args: argparse.Namespace) -> TrackerEngine:
    return open_engine(explicit_db=getattr(args, "db", None), seed=True)


def register_cli(commands: Any) -> argparse.ArgumentParser:
    return register_subparser(
        commands,
        name="item",
        context_provider=_context_provider,
        extra_registrars=(_register_adopt,),
    )


def dispatch(args: argparse.Namespace) -> dict[str, Any]:
    return tracker_dispatch(
        args,
        context_provider=_context_provider,
        extra_handlers={"adopt": _handle_adopt},
    )


def verify_item_for_create(item_id: str, factory_root: Optional[Path] = None) -> dict[str, Any]:
    engine = open_engine(factory_root=factory_root, seed=True)
    try:
        row = engine._fetch_raw_item(engine.store.conn, item_id)
        if row["status"] == "canceled":
            raise TrackerError(
                "INVALID_TRANSITION",
                f"Cannot bind canceled item {item_id} to a new workdirectory",
                exit_code=3,
            )
        return engine._hydrate_item(engine.store.conn, row)
    finally:
        engine.store.close()


def on_workdirectory_created(
    item_id: str,
    wd_name: str,
    repos: Sequence[str],
    actor: str = "coordinator",
    factory_root: Optional[Path] = None,
) -> None:
    engine = open_engine(factory_root=factory_root, seed=True)
    try:
        engine.bind_item(
            item_id=item_id,
            kind="workdirectory",
            ref=wd_name,
            binding_key=f"workdirectory:{wd_name}",
            meta={"repos": list(repos), "branch": f"otter/{wd_name}"},
            actor=actor,
        )
    finally:
        engine.store.close()


def on_workdirectory_lifecycle(
    wd_name: str,
    event: str,
    actor: str = "otter",
    factory_root: Optional[Path] = None,
) -> list[str]:
    """Release active worker leases on archive/delete without creating a DB if absent."""
    override = os.environ.get("OTTER_TRACKER_DB")
    db_path = Path(override).expanduser() if override else default_db_path(factory_root)
    if not db_path.is_file():
        return []
    if not override and is_nested_worktree(factory_root):
        return []

    touched: list[str] = []
    now_iso = format_iso(utc_now())
    store = SQLiteStore(db_path)
    try:
        engine = TrackerEngine(store)
        with store.write_tx() as conn:
            rows = conn.execute(
                """
                SELECT i.id, i.status, i.claim_owner
                FROM item_bindings b
                JOIN items i ON i.id = b.item_id
                WHERE b.kind = 'workdirectory' AND b.ref = ?
                """,
                (wd_name,),
            ).fetchall()
            for row in rows:
                item_id = row["id"]
                if row["status"] == "in_progress" or row["claim_owner"] is not None:
                    prev_owner = row["claim_owner"]
                    new_status = "ready" if row["status"] == "in_progress" else row["status"]
                    conn.execute(
                        """
                        UPDATE items
                        SET status = ?, claim_owner = NULL, claim_session = NULL,
                            claimed_at = NULL, heartbeat_at = NULL, lease_expires_at = NULL,
                            version = version + 1, updated_at = ?
                        WHERE id = ?
                        """,
                        (new_status, now_iso, item_id),
                    )
                    engine._record_event(
                        conn,
                        item_id,
                        f"workspace_{event}",
                        actor,
                        f"Workdirectory '{wd_name}' {event}; released claim from {prev_owner}",
                        now_iso,
                        payload={"workdirectory": wd_name, "event": event, "previous_owner": prev_owner},
                    )
                    touched.append(item_id)
                else:
                    engine._record_event(
                        conn,
                        item_id,
                        f"workspace_{event}",
                        actor,
                        f"Workdirectory '{wd_name}' {event}; item preserved",
                        now_iso,
                        payload={"workdirectory": wd_name, "event": event},
                    )
                    touched.append(item_id)
    finally:
        store.close()
    return touched
