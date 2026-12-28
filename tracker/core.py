"""Pure domain engine for the OtterFactory task tracker (zero repo/Git imports)."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from graphlib import CycleError, TopologicalSorter
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from .store import SQLiteStore

ALPHABET = "23456789abcdefghjkmnpqrstvwxyz"
KINDS = ("bug", "feature", "improvement", "chore", "spike")
STATUSES = ("inbox", "ready", "in_progress", "blocked", "review", "done", "canceled")
IMPACTS = ("critical", "high", "medium", "low")
PRIORITIES = ("p0", "p1", "p2", "p3")
PROJECT_KINDS = ("repo", "folder", "infra", "workspace")
BLOCKER_KINDS = ("decision", "external", "dependency")
LINK_RELS = ("depends_on", "discovered_during", "parent_of", "relates_to", "duplicates", "supersedes")
DAG_RELS = ("depends_on", "parent_of")
BINDING_KINDS = ("workdirectory", "t3_thread", "branch", "pr", "commit", "evidence", "external_ref")
CLOSE_REASONS = ("verified_merged", "verified_non_pr")
CANCEL_REASONS = ("duplicate", "wont_do", "obsolete", "invalid")

PRIORITY_RANK = {"p0": 0, "p1": 1, "p2": 2, "p3": 3}
IMPACT_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]*$")
PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class TrackerError(Exception):
    """Structured CLI error mapped to exit codes 1-4."""

    def __init__(
        self,
        code: str,
        message: str,
        exit_code: int = 1,
        details: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": False, "error": self.code, "message": self.message}
        payload.update(self.details)
        return payload


class WorkspaceObserver(Protocol):
    """Optional host integration seam (e.g., OtterFactory live Git/workdirectory state)."""

    def seed_projects(self, engine: "TrackerEngine") -> None:
        ...

    def observe_item(
        self,
        item: Mapping[str, Any],
        bindings: Sequence[Mapping[str, Any]],
        check_prs: bool = False,
    ) -> Optional[dict[str, Any]]:
        ...

    def doctor_checks(self, engine: "TrackerEngine") -> list[dict[str, Any]]:
        ...


class NoopWorkspaceObserver:
    """Default observer keeping tracker/ completely standalone."""

    def seed_projects(self, engine: "TrackerEngine") -> None:
        return None

    def observe_item(
        self,
        item: Mapping[str, Any],
        bindings: Sequence[Mapping[str, Any]],
        check_prs: bool = False,
    ) -> Optional[dict[str, Any]]:
        return None

    def doctor_checks(self, engine: "TrackerEngine") -> list[dict[str, Any]]:
        return []


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise TrackerError(
            "VALIDATION_ERROR", f"Invalid ISO-8601 timestamp: {value!r}", exit_code=1
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_lease_seconds(spec: str = "2h") -> int:
    match = re.fullmatch(r"(\d+)([smh])", spec.strip().lower())
    if not match:
        raise TrackerError(
            "VALIDATION_ERROR",
            f"Invalid lease duration {spec!r}; use e.g. 90s, 30m, 2h",
            exit_code=1,
        )
    amount, unit = int(match.group(1)), match.group(2)
    multiplier = {"s": 1, "m": 60, "h": 3600}[unit]
    seconds = amount * multiplier
    if seconds < 60 or seconds > 86400:
        raise TrackerError(
            "VALIDATION_ERROR",
            f"Lease duration {spec!r} must be between 60s and 24h",
            exit_code=1,
        )
    return seconds


def normalize_tag(tag: str) -> str:
    cleaned = tag.strip().lower()
    if not TAG_RE.fullmatch(cleaned):
        raise TrackerError(
            "VALIDATION_ERROR",
            f"Invalid tag {tag!r}; use lowercase letters, digits, '.', '_', ':', or '-'",
            exit_code=1,
        )
    return cleaned


def is_worker(actor: str) -> bool:
    lowered = actor.strip().lower()
    return lowered == "worker" or lowered.startswith("worker:")


def _generate_id() -> str:
    return "it-" + "".join(secrets.choice(ALPHABET) for _ in range(6))


def _check_choice(name: str, value: str, allowed: Sequence[str]) -> str:
    if value not in allowed:
        raise TrackerError(
            "VALIDATION_ERROR",
            f"Invalid {name} {value!r}; expected one of {', '.join(allowed)}",
            exit_code=1,
        )
    return value


class TrackerEngine:
    """Domain state machine and agent-native operations backed by SQLiteStore."""

    def __init__(
        self,
        store: SQLiteStore,
        observer: Optional[WorkspaceObserver] = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.store = store
        self.observer: WorkspaceObserver = observer or NoopWorkspaceObserver()
        self.clock = clock

    def _now_iso(self) -> str:
        return format_iso(self.clock())

    def _lookup_replay(
        self, conn: sqlite3.Connection, actor: str, request_id: Optional[str]
    ) -> Optional[dict[str, Any]]:
        if not request_id:
            return None
        row = conn.execute(
            "SELECT response_json FROM request_log WHERE actor = ? AND request_id = ?",
            (actor, request_id),
        ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["response_json"])
        payload["replayed"] = True
        return payload

    def _store_replay(
        self,
        conn: sqlite3.Connection,
        actor: str,
        request_id: Optional[str],
        command: str,
        item_id: Optional[str],
        response: Mapping[str, Any],
        now_iso: str,
    ) -> dict[str, Any]:
        payload = dict(response)
        if request_id:
            to_save = dict(payload)
            to_save.pop("replayed", None)
            conn.execute(
                "INSERT INTO request_log (actor, request_id, command, item_id, response_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (actor, request_id, command, item_id, json.dumps(to_save, sort_keys=True), now_iso),
            )
            payload["replayed"] = False
        return payload

    def _record_event(
        self,
        conn: sqlite3.Connection,
        item_id: str,
        event_type: str,
        actor: str,
        summary: str,
        now_iso: str,
        request_id: Optional[str] = None,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> None:
        conn.execute(
            "INSERT INTO item_events (item_id, event_type, actor, request_id, summary, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                item_id,
                event_type,
                actor,
                request_id,
                summary,
                json.dumps(dict(payload or {}), sort_keys=True),
                now_iso,
            ),
        )

    def _require_projects(self, conn: sqlite3.Connection, projects: Sequence[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for proj in projects:
            slug = proj.strip()
            if slug in seen:
                continue
            row = conn.execute(
                "SELECT slug FROM projects WHERE slug = ? AND active = 1", (slug,)
            ).fetchone()
            if row is None:
                known = [
                    r["slug"]
                    for r in conn.execute(
                        "SELECT slug FROM projects WHERE active = 1 ORDER BY slug"
                    ).fetchall()
                ]
                raise TrackerError(
                    "UNKNOWN_PROJECT",
                    f"Unknown project {slug!r}; register it first with 'project add'",
                    exit_code=2,
                    details={"known_projects": known},
                )
            seen.add(slug)
            cleaned.append(slug)
        if not cleaned:
            raise TrackerError(
                "VALIDATION_ERROR", "At least one project is required", exit_code=1
            )
        return cleaned

    def _fetch_raw_item(self, conn: sqlite3.Connection, item_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise TrackerError("ITEM_NOT_FOUND", f"Item {item_id!r} not found", exit_code=2)
        return row

    def _hydrate_item(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        include_details: bool = False,
    ) -> dict[str, Any]:
        item_id = row["id"]
        projects = [
            r["project"]
            for r in conn.execute(
                "SELECT project FROM item_projects WHERE item_id = ? ORDER BY is_primary DESC, project",
                (item_id,),
            ).fetchall()
        ]
        tags = [
            r["tag"]
            for r in conn.execute(
                "SELECT tag FROM item_tags WHERE item_id = ? ORDER BY tag",
                (item_id,),
            ).fetchall()
        ]
        data: dict[str, Any] = {
            "id": row["id"],
            "title": row["title"],
            "description": row["description"],
            "kind": row["kind"],
            "status": row["status"],
            "impact": row["impact"],
            "priority": row["priority"],
            "owner": row["owner"],
            "projects": projects,
            "tags": tags,
            "acceptance_criteria": json.loads(row["acceptance_criteria"]),
            "defer_until": row["defer_until"],
            "blocker_kind": row["blocker_kind"],
            "blocker_reason": row["blocker_reason"],
            "blocker_question": row["blocker_question"],
            "claim_owner": row["claim_owner"],
            "claim_session": row["claim_session"],
            "claimed_at": row["claimed_at"],
            "heartbeat_at": row["heartbeat_at"],
            "lease_expires_at": row["lease_expires_at"],
            "dedupe_key": row["dedupe_key"],
            "reopen_count": row["reopen_count"],
            "close_reason": row["close_reason"],
            "version": row["version"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "triaged_at": row["triaged_at"],
            "closed_at": row["closed_at"],
        }
        if include_details:
            data["bindings"] = self._fetch_bindings(conn, item_id)
            data["links"] = self._fetch_links(conn, item_id)
            data["events"] = [
                {
                    "seq": ev["seq"],
                    "event_type": ev["event_type"],
                    "actor": ev["actor"],
                    "request_id": ev["request_id"],
                    "summary": ev["summary"],
                    "payload": json.loads(ev["payload"]),
                    "created_at": ev["created_at"],
                }
                for ev in conn.execute(
                    "SELECT seq, event_type, actor, request_id, summary, payload, created_at "
                    "FROM item_events WHERE item_id = ? ORDER BY seq",
                    (item_id,),
                ).fetchall()
            ]
        return data

    def _fetch_bindings(self, conn: sqlite3.Connection, item_id: str) -> list[dict[str, Any]]:
        return [
            {
                "binding_key": r["binding_key"],
                "kind": r["kind"],
                "project": r["project"],
                "ref": r["ref"],
                "meta": json.loads(r["meta_json"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in conn.execute(
                "SELECT binding_key, kind, project, ref, meta_json, created_at, updated_at "
                "FROM item_bindings WHERE item_id = ? ORDER BY id",
                (item_id,),
            ).fetchall()
        ]

    def _fetch_links(self, conn: sqlite3.Connection, item_id: str) -> dict[str, list[dict[str, Any]]]:
        outgoing = [
            dict(r)
            for r in conn.execute(
                "SELECT src_id, rel, dst_id, note, created_by, created_at "
                "FROM item_links WHERE src_id = ? ORDER BY rel, dst_id",
                (item_id,),
            ).fetchall()
        ]
        incoming = [
            dict(r)
            for r in conn.execute(
                "SELECT src_id, rel, dst_id, note, created_by, created_at "
                "FROM item_links WHERE dst_id = ? ORDER BY rel, src_id",
                (item_id,),
            ).fetchall()
        ]
        return {"outgoing": outgoing, "incoming": incoming}

    def _check_expected_version(
        self, conn: sqlite3.Connection, row: sqlite3.Row, expect_version: Optional[int]
    ) -> None:
        if expect_version is not None and int(row["version"]) != int(expect_version):
            raise TrackerError(
                "VERSION_CONFLICT",
                f"Item {row['id']} is at version {row['version']}, expected {expect_version}",
                exit_code=3,
                details={"current": self._hydrate_item(conn, row)},
            )

    def _open_blockers(self, conn: sqlite3.Connection, item_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in conn.execute(
                """
                SELECT i.id, i.title, i.status
                FROM item_links l
                JOIN items i ON i.id = l.dst_id
                WHERE l.src_id = ? AND l.rel = 'depends_on' AND i.status != 'done'
                ORDER BY i.id
                """,
                (item_id,),
            ).fetchall()
        ]

    def _check_dag_acyclic(
        self, conn: sqlite3.Connection, rel: str, src_id: str, dst_id: str
    ) -> None:
        if rel not in DAG_RELS:
            return
        graph: dict[str, set[str]] = {}
        for row in conn.execute("SELECT src_id, dst_id FROM item_links WHERE rel = ?", (rel,)).fetchall():
            graph.setdefault(row["src_id"], set()).add(row["dst_id"])
        graph.setdefault(src_id, set()).add(dst_id)
        try:
            TopologicalSorter(graph).prepare()
        except CycleError as exc:
            raise TrackerError(
                "DEPENDENCY_CYCLE",
                f"Adding {src_id} --{rel}--> {dst_id} creates a cycle",
                exit_code=1,
                details={"cycle": list(exc.args[1]) if len(exc.args) > 1 else []},
            ) from exc

    def _refresh_lease_if_held(
        self, conn: sqlite3.Connection, row: sqlite3.Row, actor: str, now: datetime
    ) -> Optional[str]:
        if row["status"] == "in_progress" and row["claim_owner"] == actor:
            lease_end = format_iso(now + timedelta(seconds=7200))
            if row["lease_expires_at"] and row["claimed_at"]:
                try:
                    prev_span = int((parse_iso(row["lease_expires_at"]) - parse_iso(row["heartbeat_at"] or row["claimed_at"])).total_seconds())
                    if 60 <= prev_span <= 86400:
                        lease_end = format_iso(now + timedelta(seconds=prev_span))
                except TrackerError:
                    pass
            conn.execute(
                "UPDATE items SET heartbeat_at = ?, lease_expires_at = ?, updated_at = ? WHERE id = ?",
                (format_iso(now), lease_end, format_iso(now), row["id"]),
            )
            return lease_end
        return None

    def _refresh_project_list(
        self, conn: sqlite3.Connection, item_id: str, projects: Sequence[str]
    ) -> None:
        validated = self._require_projects(conn, projects)
        conn.execute("DELETE FROM item_projects WHERE item_id = ?", (item_id,))
        for idx, slug in enumerate(validated):
            conn.execute(
                "INSERT INTO item_projects (item_id, project, is_primary) VALUES (?, ?, ?)",
                (item_id, slug, 1 if idx == 0 else 0),
            )

    def _combine_tags(self, areas: Sequence[str] = (), tags: Sequence[str] = ()) -> list[str]:
        combined: list[str] = []
        seen: set[str] = set()
        for area in areas:
            cleaned = area.strip().lower()
            if not cleaned.startswith("area:"):
                cleaned = f"area:{cleaned}"
            norm = normalize_tag(cleaned)
            if norm not in seen:
                seen.add(norm)
                combined.append(norm)
        for tag in tags:
            norm = normalize_tag(tag)
            if norm not in seen:
                seen.add(norm)
                combined.append(norm)
        return combined

    def _new_unique_id(self, conn: sqlite3.Connection) -> str:
        for _ in range(32):
            candidate = _generate_id()
            if conn.execute("SELECT 1 FROM items WHERE id = ?", (candidate,)).fetchone() is None:
                return candidate
        raise TrackerError("ID_EXHAUSTED", "Failed to allocate unique item ID", exit_code=4)

    # --- Projects ---

    def add_project(
        self,
        slug: str,
        kind: str = "repo",
        local_path: Optional[str] = None,
        active: bool = True,
        update_existing: bool = False,
    ) -> dict[str, Any]:
        cleaned = slug.strip()
        if not PROJECT_RE.fullmatch(cleaned):
            raise TrackerError(
                "VALIDATION_ERROR", f"Invalid project slug {slug!r}", exit_code=1
            )
        _check_choice("project kind", kind, PROJECT_KINDS)
        now_iso = self._now_iso()
        with self.store.write_tx() as conn:
            existing = conn.execute(
                "SELECT slug, kind, local_path, active, created_at FROM projects WHERE slug = ?",
                (cleaned,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO projects (slug, kind, local_path, active, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (cleaned, kind, local_path, int(active), now_iso),
                )
            elif update_existing:
                conn.execute(
                    "UPDATE projects SET kind = ?, local_path = ?, active = ? WHERE slug = ?",
                    (kind, local_path, int(active), cleaned),
                )
            row = conn.execute(
                "SELECT slug, kind, local_path, active, created_at FROM projects WHERE slug = ?",
                (cleaned,),
            ).fetchone()
        return {"ok": True, "project": {**dict(row), "active": bool(row["active"])}}

    def list_projects(self, include_inactive: bool = False) -> dict[str, Any]:
        where = "" if include_inactive else "WHERE active = 1"
        rows = self.store.conn.execute(
            f"SELECT slug, kind, local_path, active, created_at FROM projects {where} ORDER BY slug"
        ).fetchall()
        return {
            "ok": True,
            "projects": [{**dict(r), "active": bool(r["active"])} for r in rows],
        }

    # --- Intake & Dedupe ---

    def dedupe(
        self,
        title: str,
        description: str = "",
        projects: Sequence[str] = (),
        dedupe_key: Optional[str] = None,
        exclude_id: Optional[str] = None,
    ) -> dict[str, Any]:
        cutoff_iso = format_iso(self.clock() - timedelta(days=30))
        candidates = self.store.find_duplicates(
            self.store.conn,
            title=title,
            description=description,
            projects=projects,
            dedupe_key=dedupe_key,
            exclude_id=exclude_id,
            cutoff_iso=cutoff_iso,
        )
        return {"ok": True, "candidates": candidates}

    def add_item(
        self,
        title: str,
        kind: str = "improvement",
        impact: str = "medium",
        projects: Sequence[str] = (),
        areas: Sequence[str] = (),
        tags: Sequence[str] = (),
        description: str = "",
        acceptance_criteria: Sequence[str] = (),
        discovered_during: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        allow_duplicate: bool = False,
        actor: str = "unknown",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned_title = title.strip()
        if not cleaned_title:
            raise TrackerError("VALIDATION_ERROR", "Title cannot be empty", exit_code=1)
        _check_choice("kind", kind, KINDS)
        _check_choice("impact", impact, IMPACTS)
        all_tags = self._combine_tags(areas, tags)
        criteria = [c.strip() for c in acceptance_criteria if c.strip()]
        now = self.clock()
        now_iso = format_iso(now)
        cutoff_iso = format_iso(now - timedelta(days=30))

        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay

            validated_projects = self._require_projects(conn, projects)
            if discovered_during:
                self._fetch_raw_item(conn, discovered_during)

            if dedupe_key:
                dup_row = conn.execute(
                    "SELECT id, title, status, priority FROM items WHERE dedupe_key = ?",
                    (dedupe_key,),
                ).fetchone()
                if dup_row is not None:
                    raise TrackerError(
                        "DUPLICATE_CANDIDATES",
                        f"Item with dedupe_key {dedupe_key!r} already exists",
                        exit_code=3,
                        details={
                            "candidates": [
                                {
                                    "id": dup_row["id"],
                                    "title": dup_row["title"],
                                    "status": dup_row["status"],
                                    "priority": dup_row["priority"],
                                    "score": 1.0,
                                    "match_type": "dedupe_key",
                                }
                            ]
                        },
                    )

            if not allow_duplicate:
                candidates = self.store.find_duplicates(
                    conn,
                    title=cleaned_title,
                    description=description,
                    projects=validated_projects,
                    dedupe_key=dedupe_key,
                    cutoff_iso=cutoff_iso,
                )
                if candidates:
                    raise TrackerError(
                        "DUPLICATE_CANDIDATES",
                        "Similar open or recently closed items found; review before passing --allow-duplicate",
                        exit_code=3,
                        details={"candidates": candidates},
                    )

            item_id = self._new_unique_id(conn)
            conn.execute(
                """
                INSERT INTO items (
                  id, title, description, kind, status, impact, priority, owner,
                  acceptance_criteria, dedupe_key, version, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'inbox', ?, NULL, NULL, ?, ?, 1, ?, ?, ?)
                """,
                (
                    item_id,
                    cleaned_title,
                    description.strip(),
                    kind,
                    impact,
                    json.dumps(criteria),
                    dedupe_key,
                    actor,
                    now_iso,
                    now_iso,
                ),
            )
            for idx, slug in enumerate(validated_projects):
                conn.execute(
                    "INSERT INTO item_projects (item_id, project, is_primary) VALUES (?, ?, ?)",
                    (item_id, slug, 1 if idx == 0 else 0),
                )
            for tag in all_tags:
                conn.execute(
                    "INSERT INTO item_tags (item_id, tag) VALUES (?, ?)", (item_id, tag)
                )
            if discovered_during:
                conn.execute(
                    "INSERT INTO item_links (src_id, rel, dst_id, note, created_by, created_at) "
                    "VALUES (?, 'discovered_during', ?, ?, ?, ?)",
                    (item_id, discovered_during, None, actor, now_iso),
                )
            self.store.sync_fts(conn, item_id)
            self._record_event(
                conn,
                item_id,
                "created",
                actor,
                f"Filed {kind} ({impact} impact) into inbox",
                now_iso,
                request_id=request_id,
                payload={
                    "projects": validated_projects,
                    "tags": all_tags,
                    "discovered_during": discovered_during,
                },
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            return self._store_replay(
                conn,
                actor,
                request_id,
                "add",
                item_id,
                {"ok": True, "item": item},
                now_iso,
            )

    # --- Triage & Edit ---

    def triage_item(
        self,
        item_id: str,
        priority: Optional[str] = None,
        owner: Optional[str] = None,
        kind: Optional[str] = None,
        impact: Optional[str] = None,
        projects: Optional[Sequence[str]] = None,
        areas: Sequence[str] = (),
        add_tags: Sequence[str] = (),
        remove_tags: Sequence[str] = (),
        acceptance_criteria: Optional[Sequence[str]] = None,
        defer_until: Optional[str] = None,
        clear_defer: bool = False,
        expect_version: Optional[int] = None,
        actor: str = "coordinator",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if is_worker(actor):
            raise TrackerError(
                "PERMISSION_DENIED",
                "Workers cannot triage items or set priority; file to inbox for coordinator/justin review",
                exit_code=1,
            )
        if priority is not None:
            _check_choice("priority", priority, PRIORITIES)
        if kind is not None:
            _check_choice("kind", kind, KINDS)
        if impact is not None:
            _check_choice("impact", impact, IMPACTS)
        defer_iso = None
        if defer_until:
            defer_iso = format_iso(parse_iso(defer_until))
        now_iso = self._now_iso()

        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            self._check_expected_version(conn, row, expect_version)
            if row["status"] in ("done", "canceled"):
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Cannot triage {row['status']} item {item_id}; reopen it first",
                    exit_code=3,
                    details={"current": self._hydrate_item(conn, row)},
                )

            new_priority = priority if priority is not None else row["priority"]
            if new_priority is None:
                raise TrackerError(
                    "VALIDATION_ERROR",
                    "Triage requires --priority (p0, p1, p2, or p3)",
                    exit_code=1,
                )
            existing_criteria = json.loads(row["acceptance_criteria"])
            new_criteria = (
                [c.strip() for c in acceptance_criteria if c.strip()]
                if acceptance_criteria is not None
                else existing_criteria
            )
            if row["status"] == "inbox" and not new_criteria:
                raise TrackerError(
                    "VALIDATION_ERROR",
                    "Promoting inbox -> ready requires at least one --accept criterion",
                    exit_code=1,
                )

            new_status = "ready" if row["status"] == "inbox" else row["status"]
            new_owner = owner if owner is not None else row["owner"]
            new_kind = kind if kind is not None else row["kind"]
            new_impact = impact if impact is not None else row["impact"]
            new_defer = None if clear_defer else (defer_iso if defer_iso is not None else row["defer_until"])
            triaged_at = row["triaged_at"] or now_iso

            conn.execute(
                """
                UPDATE items
                SET status = ?, priority = ?, owner = ?, kind = ?, impact = ?,
                    acceptance_criteria = ?, defer_until = ?, triaged_at = ?,
                    version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_status,
                    new_priority,
                    new_owner,
                    new_kind,
                    new_impact,
                    json.dumps(new_criteria),
                    new_defer,
                    triaged_at,
                    now_iso,
                    item_id,
                ),
            )
            if projects is not None:
                self._refresh_project_list(conn, item_id, projects)
            for tag in self._combine_tags(areas, add_tags):
                conn.execute(
                    "INSERT OR IGNORE INTO item_tags (item_id, tag) VALUES (?, ?)",
                    (item_id, tag),
                )
            for tag in remove_tags:
                conn.execute(
                    "DELETE FROM item_tags WHERE item_id = ? AND tag = ?",
                    (item_id, normalize_tag(tag)),
                )
            self.store.sync_fts(conn, item_id)
            self._record_event(
                conn,
                item_id,
                "triaged",
                actor,
                f"Triaged as {new_priority} ({new_impact} impact) -> {new_status}",
                now_iso,
                request_id=request_id,
                payload={
                    "from_status": row["status"],
                    "to_status": new_status,
                    "priority": new_priority,
                    "owner": new_owner,
                    "defer_until": new_defer,
                },
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            return self._store_replay(
                conn,
                actor,
                request_id,
                "triage",
                item_id,
                {"ok": True, "item": item},
                now_iso,
            )

    def edit_item(
        self,
        item_id: str,
        title: Optional[str] = None,
        description: Optional[str] = None,
        kind: Optional[str] = None,
        impact: Optional[str] = None,
        owner: Optional[str] = None,
        projects: Optional[Sequence[str]] = None,
        areas: Sequence[str] = (),
        add_tags: Sequence[str] = (),
        remove_tags: Sequence[str] = (),
        acceptance_criteria: Optional[Sequence[str]] = None,
        expect_version: Optional[int] = None,
        actor: str = "coordinator",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if kind is not None:
            _check_choice("kind", kind, KINDS)
        if impact is not None:
            _check_choice("impact", impact, IMPACTS)
        now_iso = self._now_iso()

        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            self._check_expected_version(conn, row, expect_version)

            if is_worker(actor) and row["status"] != "inbox" and acceptance_criteria is not None:
                raise TrackerError(
                    "PERMISSION_DENIED",
                    "Workers cannot edit acceptance criteria after triage; propose changes with 'note'",
                    exit_code=1,
                )

            new_title = title.strip() if title is not None else row["title"]
            if not new_title:
                raise TrackerError("VALIDATION_ERROR", "Title cannot be empty", exit_code=1)
            new_desc = description.strip() if description is not None else row["description"]
            new_kind = kind if kind is not None else row["kind"]
            new_impact = impact if impact is not None else row["impact"]
            new_owner = owner if owner is not None else row["owner"]
            new_criteria = (
                [c.strip() for c in acceptance_criteria if c.strip()]
                if acceptance_criteria is not None
                else json.loads(row["acceptance_criteria"])
            )
            conn.execute(
                """
                UPDATE items
                SET title = ?, description = ?, kind = ?, impact = ?, owner = ?,
                    acceptance_criteria = ?, version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_desc,
                    new_kind,
                    new_impact,
                    new_owner,
                    json.dumps(new_criteria),
                    now_iso,
                    item_id,
                ),
            )
            if projects is not None:
                self._refresh_project_list(conn, item_id, projects)
            for tag in self._combine_tags(areas, add_tags):
                conn.execute(
                    "INSERT OR IGNORE INTO item_tags (item_id, tag) VALUES (?, ?)",
                    (item_id, tag),
                )
            for tag in remove_tags:
                conn.execute(
                    "DELETE FROM item_tags WHERE item_id = ? AND tag = ?",
                    (item_id, normalize_tag(tag)),
                )
            self.store.sync_fts(conn, item_id)
            self._record_event(
                conn,
                item_id,
                "edited",
                actor,
                "Updated item fields",
                now_iso,
                request_id=request_id,
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            return self._store_replay(
                conn,
                actor,
                request_id,
                "edit",
                item_id,
                {"ok": True, "item": item},
                now_iso,
            )

    def defer_item(
        self,
        item_id: str,
        until: Optional[str] = None,
        clear: bool = False,
        expect_version: Optional[int] = None,
        actor: str = "coordinator",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if is_worker(actor):
            raise TrackerError(
                "PERMISSION_DENIED", "Workers cannot defer items", exit_code=1
            )
        if not clear and not until:
            raise TrackerError(
                "VALIDATION_ERROR", "Pass --until <ISO_TIMESTAMP> or --clear", exit_code=1
            )
        defer_iso = None if clear else format_iso(parse_iso(until or ""))
        now_iso = self._now_iso()
        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            self._check_expected_version(conn, row, expect_version)
            conn.execute(
                "UPDATE items SET defer_until = ?, version = version + 1, updated_at = ? WHERE id = ?",
                (defer_iso, now_iso, item_id),
            )
            summary = "Cleared deferral" if clear else f"Deferred until {defer_iso}"
            self._record_event(
                conn, item_id, "edited", actor, summary, now_iso, request_id=request_id
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            return self._store_replay(
                conn, actor, request_id, "defer", item_id, {"ok": True, "item": item}, now_iso
            )

    # --- Queries ---

    def _ready_rows(
        self, conn: sqlite3.Connection, now_iso: str, project: Optional[str] = None
    ) -> list[sqlite3.Row]:
        params: list[Any] = [now_iso, now_iso]
        project_sql = ""
        if project:
            project_sql = "AND EXISTS (SELECT 1 FROM item_projects ip WHERE ip.item_id = i.id AND ip.project = ?)"
            params.append(project)
        rows = conn.execute(
            f"""
            SELECT i.*
            FROM items i
            WHERE i.status = 'ready'
              AND (i.defer_until IS NULL OR i.defer_until <= ?)
              AND (i.claim_owner IS NULL OR i.lease_expires_at IS NULL OR i.lease_expires_at <= ?)
              AND NOT EXISTS (
                SELECT 1
                FROM item_links l
                JOIN items dep ON dep.id = l.dst_id
                WHERE l.src_id = i.id AND l.rel = 'depends_on' AND dep.status != 'done'
              )
              {project_sql}
            """,
            params,
        ).fetchall()
        return sorted(
            rows,
            key=lambda r: (
                PRIORITY_RANK.get(r["priority"] or "p3", 9),
                IMPACT_RANK.get(r["impact"], 9),
                r["created_at"],
                r["id"],
            ),
        )

    def ready_items(
        self,
        project: Optional[str] = None,
        tag: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict[str, Any]:
        now_iso = self._now_iso()
        conn = self.store.conn
        rows = self._ready_rows(conn, now_iso, project=project)
        items = [self._hydrate_item(conn, row) for row in rows]
        if tag:
            norm = normalize_tag(tag)
            items = [it for it in items if norm in it["tags"]]
        if limit is not None:
            items = items[:limit]
        return {"ok": True, "items": items}

    def list_items(
        self,
        status: Optional[str] = None,
        project: Optional[str] = None,
        kind: Optional[str] = None,
        impact: Optional[str] = None,
        priority: Optional[str] = None,
        tag: Optional[str] = None,
        owner: Optional[str] = None,
        claim_owner: Optional[str] = None,
        workdirectory: Optional[str] = None,
        include_closed: bool = False,
        limit: Optional[int] = None,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            _check_choice("status", status, STATUSES)
            clauses.append("i.status = ?")
            params.append(status)
        elif not include_closed:
            clauses.append("i.status NOT IN ('done', 'canceled')")
        if kind:
            _check_choice("kind", kind, KINDS)
            clauses.append("i.kind = ?")
            params.append(kind)
        if impact:
            _check_choice("impact", impact, IMPACTS)
            clauses.append("i.impact = ?")
            params.append(impact)
        if priority:
            _check_choice("priority", priority, PRIORITIES)
            clauses.append("i.priority = ?")
            params.append(priority)
        if owner:
            clauses.append("i.owner = ?")
            params.append(owner)
        if claim_owner:
            clauses.append("i.claim_owner = ?")
            params.append(claim_owner)
        if project:
            clauses.append(
                "EXISTS (SELECT 1 FROM item_projects ip WHERE ip.item_id = i.id AND ip.project = ?)"
            )
            params.append(project)
        if tag:
            clauses.append(
                "EXISTS (SELECT 1 FROM item_tags it WHERE it.item_id = i.id AND it.tag = ?)"
            )
            params.append(normalize_tag(tag))
        if workdirectory:
            clauses.append(
                "EXISTS (SELECT 1 FROM item_bindings ib WHERE ib.item_id = i.id AND ib.kind = 'workdirectory' AND ib.ref = ?)"
            )
            params.append(workdirectory)

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self.store.conn
        rows = conn.execute(f"SELECT i.* FROM items i {where}", params).fetchall()
        rows = sorted(
            rows,
            key=lambda r: (
                PRIORITY_RANK.get(r["priority"] or "p9", 9),
                IMPACT_RANK.get(r["impact"], 9),
                r["updated_at"],
                r["id"],
            ),
        )
        if limit is not None:
            rows = rows[:limit]
        return {"ok": True, "items": [self._hydrate_item(conn, row) for row in rows]}

    def show_item(self, item_id: str, check_prs: bool = False) -> dict[str, Any]:
        conn = self.store.conn
        row = self._fetch_raw_item(conn, item_id)
        item = self._hydrate_item(conn, row, include_details=True)
        observed = self.observer.observe_item(item, item["bindings"], check_prs=check_prs)
        result: dict[str, Any] = {"ok": True, "item": item}
        if observed is not None:
            result["observed_workspace"] = observed
        return result

    def context_packet(
        self,
        item_id: str,
        event_limit: int = 8,
        check_prs: bool = False,
    ) -> dict[str, Any]:
        conn = self.store.conn
        row = self._fetch_raw_item(conn, item_id)
        item = self._hydrate_item(conn, row, include_details=False)
        bindings = self._fetch_bindings(conn, item_id)
        links = self._fetch_links(conn, item_id)
        events = [
            {
                "seq": ev["seq"],
                "event_type": ev["event_type"],
                "actor": ev["actor"],
                "summary": ev["summary"],
                "created_at": ev["created_at"],
            }
            for ev in conn.execute(
                "SELECT seq, event_type, actor, summary, created_at "
                "FROM item_events WHERE item_id = ? ORDER BY seq DESC LIMIT ?",
                (item_id, max(1, event_limit)),
            ).fetchall()
        ]
        events.reverse()
        observed = self.observer.observe_item(item, bindings, check_prs=check_prs)
        return {
            "ok": True,
            "item": item,
            "bindings": bindings,
            "observed_workspace": observed,
            "open_blockers": self._open_blockers(conn, item_id),
            "links": {
                "depends_on": [l["dst_id"] for l in links["outgoing"] if l["rel"] == "depends_on"],
                "discovered_during_children": [
                    l["src_id"] for l in links["incoming"] if l["rel"] == "discovered_during"
                ],
                "discovered_during_parent": [
                    l["dst_id"] for l in links["outgoing"] if l["rel"] == "discovered_during"
                ],
            },
            "recent_events": events,
        }

    # --- Claims, Leases, Notes & Blockers ---

    def claim_item(
        self,
        item_id: Optional[str] = None,
        next_ready: bool = False,
        project: Optional[str] = None,
        actor: str = "unknown",
        session: Optional[str] = None,
        lease: str = "2h",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if not item_id and not next_ready:
            raise TrackerError(
                "VALIDATION_ERROR", "Pass an item ID or --next", exit_code=1
            )
        if item_id and next_ready:
            raise TrackerError(
                "VALIDATION_ERROR", "Pass either an item ID or --next, not both", exit_code=1
            )
        lease_secs = parse_lease_seconds(lease)
        now = self.clock()
        now_iso = format_iso(now)
        expires_iso = format_iso(now + timedelta(seconds=lease_secs))

        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay

            if next_ready:
                candidates = self._ready_rows(conn, now_iso, project=project)
                if not candidates:
                    raise TrackerError(
                        "NO_READY_ITEMS",
                        "No claimable ready items match the filter",
                        exit_code=3,
                        details={"project": project},
                    )
                target_id = candidates[0]["id"]
            else:
                target_id = item_id or ""

            row = self._fetch_raw_item(conn, target_id)

            # Idempotent self-claim refresh when already held by the same actor/session.
            if (
                row["status"] == "in_progress"
                and row["claim_owner"] == actor
                and (not session or not row["claim_session"] or row["claim_session"] == session)
                and row["lease_expires_at"]
                and row["lease_expires_at"] > now_iso
            ):
                conn.execute(
                    "UPDATE items SET heartbeat_at = ?, lease_expires_at = ?, updated_at = ? WHERE id = ?",
                    (now_iso, expires_iso, now_iso, target_id),
                )
                item = self._hydrate_item(conn, self._fetch_raw_item(conn, target_id))
                return self._store_replay(
                    conn,
                    actor,
                    request_id,
                    "claim",
                    target_id,
                    {"ok": True, "item": item, "refreshed": True},
                    now_iso,
                )

            if row["status"] == "in_progress":
                expired = bool(row["lease_expires_at"] and row["lease_expires_at"] <= now_iso)
                hint = (
                    "Lease expired; inspect live workspace state then use 'reclaim --reason ...'"
                    if expired
                    else "Item is currently claimed by another active actor"
                )
                raise TrackerError(
                    "ALREADY_CLAIMED",
                    hint,
                    exit_code=3,
                    details={
                        "expired": expired,
                        "current": {
                            "id": row["id"],
                            "status": row["status"],
                            "claim_owner": row["claim_owner"],
                            "lease_expires_at": row["lease_expires_at"],
                            "version": row["version"],
                        },
                    },
                )

            if row["status"] != "ready":
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Only ready items can be claimed (current status: {row['status']})",
                    exit_code=3,
                    details={"current": self._hydrate_item(conn, row)},
                )

            blockers = self._open_blockers(conn, target_id)
            if blockers:
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Item {target_id} has unfinished dependencies",
                    exit_code=3,
                    details={"open_blockers": blockers},
                )

            cursor = conn.execute(
                """
                UPDATE items
                SET status = 'in_progress',
                    claim_owner = ?,
                    claim_session = ?,
                    claimed_at = ?,
                    heartbeat_at = ?,
                    lease_expires_at = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND status = 'ready'
                  AND (claim_owner IS NULL OR lease_expires_at IS NULL OR lease_expires_at <= ?)
                """,
                (actor, session, now_iso, now_iso, expires_iso, now_iso, target_id, now_iso),
            )
            if cursor.rowcount != 1:
                current = self._fetch_raw_item(conn, target_id)
                raise TrackerError(
                    "ALREADY_CLAIMED",
                    "Item was claimed concurrently by another actor",
                    exit_code=3,
                    details={
                        "current": {
                            "id": current["id"],
                            "status": current["status"],
                            "claim_owner": current["claim_owner"],
                            "lease_expires_at": current["lease_expires_at"],
                            "version": current["version"],
                        }
                    },
                )

            self._record_event(
                conn,
                target_id,
                "claimed",
                actor,
                f"Claimed by {actor} until {expires_iso}",
                now_iso,
                request_id=request_id,
                payload={"session": session, "lease_expires_at": expires_iso},
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, target_id))
            return self._store_replay(
                conn,
                actor,
                request_id,
                "claim",
                target_id,
                {"ok": True, "item": item},
                now_iso,
            )

    def heartbeat_item(
        self,
        item_id: str,
        actor: str,
        lease: str = "2h",
    ) -> dict[str, Any]:
        lease_secs = parse_lease_seconds(lease)
        now = self.clock()
        now_iso = format_iso(now)
        expires_iso = format_iso(now + timedelta(seconds=lease_secs))
        with self.store.write_tx() as conn:
            row = self._fetch_raw_item(conn, item_id)
            if (
                row["status"] != "in_progress"
                or row["claim_owner"] != actor
                or (row["lease_expires_at"] and row["lease_expires_at"] <= now_iso)
            ):
                raise TrackerError(
                    "LEASE_NOT_HELD",
                    f"Actor {actor!r} does not hold an active lease on {item_id}",
                    exit_code=3,
                    details={
                        "current": {
                            "status": row["status"],
                            "claim_owner": row["claim_owner"],
                            "lease_expires_at": row["lease_expires_at"],
                        }
                    },
                )
            conn.execute(
                "UPDATE items SET heartbeat_at = ?, lease_expires_at = ?, updated_at = ? WHERE id = ?",
                (now_iso, expires_iso, now_iso, item_id),
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
        return {"ok": True, "item": item}

    def release_item(
        self,
        item_id: str,
        actor: str,
        reason: str = "released",
        force: bool = False,
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        now_iso = self._now_iso()
        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            if row["status"] != "in_progress":
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Cannot release item in status {row['status']!r}",
                    exit_code=3,
                    details={"current": self._hydrate_item(conn, row)},
                )
            if row["claim_owner"] != actor:
                if not force or is_worker(actor):
                    raise TrackerError(
                        "PERMISSION_DENIED",
                        "Only the lease holder (or coordinator/justin with --force) can release this claim",
                        exit_code=1,
                    )
            prev_owner = row["claim_owner"]
            conn.execute(
                """
                UPDATE items
                SET status = 'ready', claim_owner = NULL, claim_session = NULL,
                    claimed_at = NULL, heartbeat_at = NULL, lease_expires_at = NULL,
                    version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, item_id),
            )
            self._record_event(
                conn,
                item_id,
                "released",
                actor,
                f"Released claim from {prev_owner}: {reason}",
                now_iso,
                request_id=request_id,
                payload={"previous_owner": prev_owner, "reason": reason, "force": force},
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            return self._store_replay(
                conn,
                actor,
                request_id,
                "release",
                item_id,
                {"ok": True, "item": item},
                now_iso,
            )

    def reclaim_item(
        self,
        item_id: str,
        actor: str,
        reason: str,
        session: Optional[str] = None,
        lease: str = "2h",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if not reason.strip():
            raise TrackerError(
                "VALIDATION_ERROR", "reclaim requires a non-empty --reason", exit_code=1
            )
        lease_secs = parse_lease_seconds(lease)
        now = self.clock()
        now_iso = format_iso(now)
        expires_iso = format_iso(now + timedelta(seconds=lease_secs))

        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            if row["status"] != "in_progress":
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Only in_progress items can be reclaimed (current status: {row['status']})",
                    exit_code=3,
                    details={"current": self._hydrate_item(conn, row)},
                )
            if row["lease_expires_at"] and row["lease_expires_at"] > now_iso:
                raise TrackerError(
                    "ALREADY_CLAIMED",
                    f"Lease held by {row['claim_owner']} has not expired yet ({row['lease_expires_at']})",
                    exit_code=3,
                    details={
                        "expired": False,
                        "current": {
                            "claim_owner": row["claim_owner"],
                            "lease_expires_at": row["lease_expires_at"],
                            "version": row["version"],
                        },
                    },
                )
            prev_owner = row["claim_owner"]
            conn.execute(
                """
                UPDATE items
                SET claim_owner = ?, claim_session = ?, claimed_at = ?, heartbeat_at = ?,
                    lease_expires_at = ?, version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (actor, session, now_iso, now_iso, expires_iso, now_iso, item_id),
            )
            self._record_event(
                conn,
                item_id,
                "reclaimed",
                actor,
                f"Reclaimed expired lease from {prev_owner}: {reason.strip()}",
                now_iso,
                request_id=request_id,
                payload={"previous_owner": prev_owner, "reason": reason.strip(), "lease_expires_at": expires_iso},
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            bindings = self._fetch_bindings(conn, item_id)
            observed = self.observer.observe_item(item, bindings, check_prs=False)
            payload: dict[str, Any] = {"ok": True, "item": item}
            if observed is not None:
                payload["observed_workspace"] = observed
            return self._store_replay(
                conn, actor, request_id, "reclaim", item_id, payload, now_iso
            )

    def handoff_item(
        self,
        item_id: str,
        to_actor: str,
        summary: str,
        next_step: str = "",
        lease: str = "2h",
        actor: str = "unknown",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        target = to_actor.strip()
        if not target or not summary.strip():
            raise TrackerError(
                "VALIDATION_ERROR", "handoff requires --to and --summary", exit_code=1
            )
        now = self.clock()
        now_iso = format_iso(now)
        lease_secs = parse_lease_seconds(lease)
        expires_iso = format_iso(now + timedelta(seconds=lease_secs))

        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            if row["status"] != "in_progress":
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Only in_progress items can be handed off (current status: {row['status']})",
                    exit_code=3,
                    details={"current": self._hydrate_item(conn, row)},
                )
            if row["claim_owner"] != actor and is_worker(actor):
                raise TrackerError(
                    "PERMISSION_DENIED",
                    "Workers can only hand off an item they currently hold",
                    exit_code=1,
                )
            prev_owner = row["claim_owner"]
            if target.lower() == "unassigned":
                conn.execute(
                    """
                    UPDATE items
                    SET status = 'ready', claim_owner = NULL, claim_session = NULL,
                        claimed_at = NULL, heartbeat_at = NULL, lease_expires_at = NULL,
                        version = version + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (now_iso, item_id),
                )
                msg = f"Handed off from {prev_owner} to ready queue: {summary.strip()}"
            else:
                conn.execute(
                    """
                    UPDATE items
                    SET claim_owner = ?, claim_session = NULL, claimed_at = ?,
                        heartbeat_at = ?, lease_expires_at = ?,
                        version = version + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (target, now_iso, now_iso, expires_iso, now_iso, item_id),
                )
                msg = f"Handed off from {prev_owner} to {target}: {summary.strip()}"
            self._record_event(
                conn,
                item_id,
                "handoff",
                actor,
                msg,
                now_iso,
                request_id=request_id,
                payload={
                    "from": prev_owner,
                    "to": target,
                    "summary": summary.strip(),
                    "next_step": next_step.strip(),
                },
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            return self._store_replay(
                conn, actor, request_id, "handoff", item_id, {"ok": True, "item": item}, now_iso
            )

    def add_note(
        self,
        item_id: str,
        summary: str,
        actor: str = "unknown",
        payload: Optional[Mapping[str, Any]] = None,
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned = summary.strip()
        if not cleaned:
            raise TrackerError("VALIDATION_ERROR", "Note summary cannot be empty", exit_code=1)
        now = self.clock()
        now_iso = format_iso(now)
        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            lease_end = self._refresh_lease_if_held(conn, row, actor, now)
            conn.execute("UPDATE items SET updated_at = ? WHERE id = ?", (now_iso, item_id))
            self._record_event(
                conn,
                item_id,
                "note",
                actor,
                cleaned,
                now_iso,
                request_id=request_id,
                payload=payload,
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            return self._store_replay(
                conn,
                actor,
                request_id,
                "note",
                item_id,
                {"ok": True, "item": item, "lease_refreshed_until": lease_end},
                now_iso,
            )

    def block_item(
        self,
        item_id: str,
        blocker_kind: str,
        reason: str,
        question: Optional[str] = None,
        depends_on: Optional[str] = None,
        actor: str = "unknown",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        _check_choice("blocker kind", blocker_kind, BLOCKER_KINDS)
        if not reason.strip():
            raise TrackerError("VALIDATION_ERROR", "Blocker --reason is required", exit_code=1)
        if blocker_kind == "decision" and not (question and question.strip()):
            raise TrackerError(
                "VALIDATION_ERROR",
                "Decision blockers require --question for Justin",
                exit_code=1,
            )
        now_iso = self._now_iso()
        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            if row["status"] not in ("ready", "in_progress"):
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Cannot block item in status {row['status']!r}",
                    exit_code=3,
                    details={"current": self._hydrate_item(conn, row)},
                )
            if depends_on:
                self._fetch_raw_item(conn, depends_on)
                self._check_dag_acyclic(conn, "depends_on", item_id, depends_on)
                conn.execute(
                    "INSERT OR IGNORE INTO item_links (src_id, rel, dst_id, note, created_by, created_at) "
                    "VALUES (?, 'depends_on', ?, ?, ?, ?)",
                    (item_id, depends_on, reason.strip(), actor, now_iso),
                )
            conn.execute(
                """
                UPDATE items
                SET status = 'blocked', blocker_kind = ?, blocker_reason = ?, blocker_question = ?,
                    version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (
                    blocker_kind,
                    reason.strip(),
                    question.strip() if question else None,
                    now_iso,
                    item_id,
                ),
            )
            self._record_event(
                conn,
                item_id,
                "blocked",
                actor,
                f"Blocked ({blocker_kind}): {reason.strip()}",
                now_iso,
                request_id=request_id,
                payload={
                    "blocker_kind": blocker_kind,
                    "reason": reason.strip(),
                    "question": question.strip() if question else None,
                    "depends_on": depends_on,
                },
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            return self._store_replay(
                conn, actor, request_id, "block", item_id, {"ok": True, "item": item}, now_iso
            )

    def unblock_item(
        self,
        item_id: str,
        summary: str = "Unblocked",
        keep_claim: bool = False,
        lease: str = "2h",
        actor: str = "unknown",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        now = self.clock()
        now_iso = format_iso(now)
        lease_secs = parse_lease_seconds(lease)
        expires_iso = format_iso(now + timedelta(seconds=lease_secs))
        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            if row["status"] != "blocked":
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Only blocked items can be unblocked (current status: {row['status']})",
                    exit_code=3,
                    details={"current": self._hydrate_item(conn, row)},
                )
            if keep_claim and row["claim_owner"] == actor:
                new_status = "in_progress"
                conn.execute(
                    """
                    UPDATE items
                    SET status = 'in_progress', blocker_kind = NULL, blocker_reason = NULL,
                        blocker_question = NULL, heartbeat_at = ?, lease_expires_at = ?,
                        version = version + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (now_iso, expires_iso, now_iso, item_id),
                )
            else:
                new_status = "ready"
                conn.execute(
                    """
                    UPDATE items
                    SET status = 'ready', blocker_kind = NULL, blocker_reason = NULL,
                        blocker_question = NULL, claim_owner = NULL, claim_session = NULL,
                        claimed_at = NULL, heartbeat_at = NULL, lease_expires_at = NULL,
                        version = version + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (now_iso, item_id),
                )
            self._record_event(
                conn,
                item_id,
                "unblocked",
                actor,
                summary.strip() or "Unblocked",
                now_iso,
                request_id=request_id,
                payload={"to_status": new_status},
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            return self._store_replay(
                conn, actor, request_id, "unblock", item_id, {"ok": True, "item": item}, now_iso
            )

    # --- Links & Bindings ---

    def link_items(
        self,
        src_id: str,
        rel: str,
        dst_id: str,
        note: Optional[str] = None,
        actor: str = "unknown",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        _check_choice("link relation", rel, LINK_RELS)
        if src_id == dst_id:
            raise TrackerError("VALIDATION_ERROR", "Cannot link an item to itself", exit_code=1)
        now_iso = self._now_iso()
        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            self._fetch_raw_item(conn, src_id)
            self._fetch_raw_item(conn, dst_id)
            self._check_dag_acyclic(conn, rel, src_id, dst_id)
            conn.execute(
                "INSERT OR REPLACE INTO item_links (src_id, rel, dst_id, note, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (src_id, rel, dst_id, note, actor, now_iso),
            )
            self._record_event(
                conn,
                src_id,
                "linked",
                actor,
                f"Linked {rel} -> {dst_id}",
                now_iso,
                request_id=request_id,
                payload={"rel": rel, "dst_id": dst_id, "note": note},
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, src_id), include_details=True)
            return self._store_replay(
                conn, actor, request_id, "link", src_id, {"ok": True, "item": item}, now_iso
            )

    def unlink_items(
        self,
        src_id: str,
        rel: str,
        dst_id: str,
        actor: str = "unknown",
    ) -> dict[str, Any]:
        _check_choice("link relation", rel, LINK_RELS)
        now_iso = self._now_iso()
        with self.store.write_tx() as conn:
            self._fetch_raw_item(conn, src_id)
            cur = conn.execute(
                "DELETE FROM item_links WHERE src_id = ? AND rel = ? AND dst_id = ?",
                (src_id, rel, dst_id),
            )
            if cur.rowcount:
                self._record_event(
                    conn,
                    src_id,
                    "unlinked",
                    actor,
                    f"Removed link {rel} -> {dst_id}",
                    now_iso,
                    payload={"rel": rel, "dst_id": dst_id},
                )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, src_id), include_details=True)
        return {"ok": True, "removed": bool(cur.rowcount), "item": item}

    def bind_item(
        self,
        item_id: str,
        kind: str,
        ref: str,
        binding_key: Optional[str] = None,
        project: Optional[str] = None,
        meta: Optional[Mapping[str, Any]] = None,
        actor: str = "unknown",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        _check_choice("binding kind", kind, BINDING_KINDS)
        cleaned_ref = ref.strip()
        if not cleaned_ref:
            raise TrackerError("VALIDATION_ERROR", "Binding --ref cannot be empty", exit_code=1)
        key = (binding_key or f"{kind}:{project + ':' if project else ''}{cleaned_ref}").strip()
        now = self.clock()
        now_iso = format_iso(now)
        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            existing = conn.execute(
                "SELECT id, item_id, meta_json FROM item_bindings WHERE binding_key = ?", (key,)
            ).fetchone()
            if existing is not None and existing["item_id"] != item_id:
                raise TrackerError(
                    "BINDING_CONFLICT",
                    f"Binding key {key!r} is already bound to {existing['item_id']}",
                    exit_code=3,
                    details={"existing_item_id": existing["item_id"], "binding_key": key},
                )
            merged_meta = dict(json.loads(existing["meta_json"])) if existing else {}
            if meta:
                merged_meta.update(meta)
            if existing:
                conn.execute(
                    "UPDATE item_bindings SET kind = ?, project = ?, ref = ?, meta_json = ?, updated_at = ? "
                    "WHERE binding_key = ?",
                    (kind, project, cleaned_ref, json.dumps(merged_meta, sort_keys=True), now_iso, key),
                )
            else:
                conn.execute(
                    "INSERT INTO item_bindings (item_id, binding_key, kind, project, ref, meta_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (item_id, key, kind, project, cleaned_ref, json.dumps(merged_meta, sort_keys=True), now_iso, now_iso),
                )
            self._refresh_lease_if_held(conn, row, actor, now)
            conn.execute("UPDATE items SET updated_at = ? WHERE id = ?", (now_iso, item_id))
            self._record_event(
                conn,
                item_id,
                "bound",
                actor,
                f"Bound {kind}: {cleaned_ref}",
                now_iso,
                request_id=request_id,
                payload={"binding_key": key, "kind": kind, "project": project, "ref": cleaned_ref, "meta": merged_meta},
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id), include_details=True)
            return self._store_replay(
                conn, actor, request_id, "bind", item_id, {"ok": True, "item": item}, now_iso
            )

    # --- Completion, Reopen & Cancel ---

    def review_item(
        self,
        item_id: str,
        evidence: str,
        actor: str = "unknown",
        meta: Optional[Mapping[str, Any]] = None,
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned = evidence.strip()
        if not cleaned:
            raise TrackerError(
                "EVIDENCE_REQUIRED",
                "Moving an item to review requires non-empty --evidence",
                exit_code=1,
            )
        now_iso = self._now_iso()
        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            if row["status"] != "in_progress":
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Only in_progress items can move to review (current status: {row['status']})",
                    exit_code=3,
                    details={"current": self._hydrate_item(conn, row)},
                )
            conn.execute(
                """
                UPDATE items
                SET status = 'review', blocker_kind = NULL, blocker_reason = NULL,
                    blocker_question = NULL, claim_owner = NULL, claim_session = NULL,
                    claimed_at = NULL, heartbeat_at = NULL, lease_expires_at = NULL,
                    version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, item_id),
            )
            ev_key = f"evidence:{item_id}:review:{row['version'] + 1}"
            conn.execute(
                "INSERT OR REPLACE INTO item_bindings (item_id, binding_key, kind, project, ref, meta_json, created_at, updated_at) "
                "VALUES (?, ?, 'evidence', NULL, ?, ?, ?, ?)",
                (item_id, ev_key, cleaned, json.dumps(dict(meta or {"stage": "review"}), sort_keys=True), now_iso, now_iso),
            )
            self._record_event(
                conn,
                item_id,
                "review_ready",
                actor,
                f"Ready for review: {cleaned}",
                now_iso,
                request_id=request_id,
                payload={"evidence": cleaned, "meta": dict(meta or {})},
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id), include_details=True)
            return self._store_replay(
                conn, actor, request_id, "review", item_id, {"ok": True, "item": item}, now_iso
            )

    def close_item(
        self,
        item_id: str,
        reason: str,
        evidence: str,
        verified_by: Optional[str] = None,
        meta: Optional[Mapping[str, Any]] = None,
        actor: str = "coordinator",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        _check_choice("close reason", reason, CLOSE_REASONS)
        cleaned = evidence.strip()
        if not cleaned:
            raise TrackerError(
                "EVIDENCE_REQUIRED",
                "Closing an item requires non-empty --evidence",
                exit_code=1,
            )
        meta_dict = dict(meta or {})
        now_iso = self._now_iso()
        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            bindings = self._fetch_bindings(conn, item_id)
            has_pr = any(b["kind"] == "pr" for b in bindings)

            if row["status"] == "review":
                if (
                    reason == "verified_merged"
                    and is_worker(actor)
                    and not meta_dict.get("mergeSha")
                    and verified_by != "justin"
                ):
                    raise TrackerError(
                        "PERMISSION_DENIED",
                        "Closing as verified_merged by a worker requires mergeSha metadata or --verified-by justin",
                        exit_code=1,
                    )
            elif row["status"] == "in_progress":
                if (has_pr or reason == "verified_merged") and verified_by != "justin":
                    raise TrackerError(
                        "INVALID_TRANSITION",
                        "PR-backed or merged work must pass through 'review' before closing",
                        exit_code=3,
                        details={"current": self._hydrate_item(conn, row)},
                    )
            else:
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Cannot close item in status {row['status']!r}",
                    exit_code=3,
                    details={"current": self._hydrate_item(conn, row)},
                )

            conn.execute(
                """
                UPDATE items
                SET status = 'done', close_reason = ?, closed_at = ?,
                    blocker_kind = NULL, blocker_reason = NULL, blocker_question = NULL,
                    claim_owner = NULL, claim_session = NULL, claimed_at = NULL,
                    heartbeat_at = NULL, lease_expires_at = NULL,
                    version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (reason, now_iso, now_iso, item_id),
            )
            ev_key = f"evidence:{item_id}:close:{row['version'] + 1}"
            meta_dict.setdefault("stage", "close")
            meta_dict.setdefault("reason", reason)
            if verified_by:
                meta_dict["verified_by"] = verified_by
            conn.execute(
                "INSERT OR REPLACE INTO item_bindings (item_id, binding_key, kind, project, ref, meta_json, created_at, updated_at) "
                "VALUES (?, ?, 'evidence', NULL, ?, ?, ?, ?)",
                (item_id, ev_key, cleaned, json.dumps(meta_dict, sort_keys=True), now_iso, now_iso),
            )
            self._record_event(
                conn,
                item_id,
                "closed",
                actor,
                f"Closed ({reason}): {cleaned}",
                now_iso,
                request_id=request_id,
                payload={"reason": reason, "evidence": cleaned, "meta": meta_dict},
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id), include_details=True)
            return self._store_replay(
                conn, actor, request_id, "close", item_id, {"ok": True, "item": item}, now_iso
            )

    def reopen_item(
        self,
        item_id: str,
        reason: str,
        claim: bool = False,
        lease: str = "2h",
        actor: str = "coordinator",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if not reason.strip():
            raise TrackerError("VALIDATION_ERROR", "reopen requires --reason", exit_code=1)
        now = self.clock()
        now_iso = format_iso(now)
        lease_secs = parse_lease_seconds(lease)
        expires_iso = format_iso(now + timedelta(seconds=lease_secs))
        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            if row["status"] not in ("done", "canceled", "review"):
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Cannot reopen item in status {row['status']!r}",
                    exit_code=3,
                    details={"current": self._hydrate_item(conn, row)},
                )
            inc_reopen = 1 if row["status"] in ("done", "canceled") else 0
            if claim:
                conn.execute(
                    """
                    UPDATE items
                    SET status = 'in_progress', close_reason = NULL, closed_at = NULL,
                        reopen_count = reopen_count + ?, claim_owner = ?, claimed_at = ?,
                        heartbeat_at = ?, lease_expires_at = ?, version = version + 1,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (inc_reopen, actor, now_iso, now_iso, expires_iso, now_iso, item_id),
                )
                to_status = "in_progress"
            else:
                to_status = "ready" if row["priority"] is not None else "inbox"
                conn.execute(
                    """
                    UPDATE items
                    SET status = ?, close_reason = NULL, closed_at = NULL,
                        reopen_count = reopen_count + ?, claim_owner = NULL,
                        claim_session = NULL, claimed_at = NULL, heartbeat_at = NULL,
                        lease_expires_at = NULL, version = version + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (to_status, inc_reopen, now_iso, item_id),
                )
            self._record_event(
                conn,
                item_id,
                "reopened",
                actor,
                f"Reopened ({row['status']} -> {to_status}): {reason.strip()}",
                now_iso,
                request_id=request_id,
                payload={"from_status": row["status"], "to_status": to_status, "reason": reason.strip()},
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            return self._store_replay(
                conn, actor, request_id, "reopen", item_id, {"ok": True, "item": item}, now_iso
            )

    def cancel_item(
        self,
        item_id: str,
        reason: str,
        duplicate_of: Optional[str] = None,
        note: str = "",
        actor: str = "coordinator",
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        _check_choice("cancel reason", reason, CANCEL_REASONS)
        if reason == "duplicate" and not duplicate_of:
            raise TrackerError(
                "VALIDATION_ERROR",
                "Canceling as duplicate requires --duplicate-of <ITEM_ID>",
                exit_code=1,
            )
        now_iso = self._now_iso()
        with self.store.write_tx() as conn:
            replay = self._lookup_replay(conn, actor, request_id)
            if replay is not None:
                return replay
            row = self._fetch_raw_item(conn, item_id)
            if row["status"] == "canceled":
                raise TrackerError(
                    "INVALID_TRANSITION",
                    f"Item {item_id} is already canceled",
                    exit_code=3,
                    details={"current": self._hydrate_item(conn, row)},
                )
            if is_worker(actor) and not (
                row["created_by"] == actor
                and row["status"] == "inbox"
                and reason in ("duplicate", "invalid")
            ):
                raise TrackerError(
                    "PERMISSION_DENIED",
                    "Workers may only cancel their own inbox items as duplicate or invalid",
                    exit_code=1,
                )
            if duplicate_of:
                if duplicate_of == item_id:
                    raise TrackerError(
                        "VALIDATION_ERROR", "Item cannot duplicate itself", exit_code=1
                    )
                self._fetch_raw_item(conn, duplicate_of)
                conn.execute(
                    "INSERT OR IGNORE INTO item_links (src_id, rel, dst_id, note, created_by, created_at) "
                    "VALUES (?, 'duplicates', ?, ?, ?, ?)",
                    (item_id, duplicate_of, note.strip() or None, actor, now_iso),
                )
            conn.execute(
                """
                UPDATE items
                SET status = 'canceled', close_reason = ?, closed_at = ?,
                    blocker_kind = NULL, blocker_reason = NULL, blocker_question = NULL,
                    claim_owner = NULL, claim_session = NULL, claimed_at = NULL,
                    heartbeat_at = NULL, lease_expires_at = NULL,
                    version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (reason, now_iso, now_iso, item_id),
            )
            detail = f" ({note.strip()})" if note.strip() else ""
            dup_msg = f" of {duplicate_of}" if duplicate_of else ""
            self._record_event(
                conn,
                item_id,
                "canceled",
                actor,
                f"Canceled as {reason}{dup_msg}{detail}",
                now_iso,
                request_id=request_id,
                payload={"reason": reason, "duplicate_of": duplicate_of, "note": note.strip()},
            )
            item = self._hydrate_item(conn, self._fetch_raw_item(conn, item_id))
            return self._store_replay(
                conn, actor, request_id, "cancel", item_id, {"ok": True, "item": item}, now_iso
            )

    # --- Coordinator Report & Doctor ---

    def report(
        self,
        since: Optional[str] = None,
        project: Optional[str] = None,
        check_prs: bool = False,
    ) -> dict[str, Any]:
        now = self.clock()
        now_iso = format_iso(now)
        since_iso = format_iso(parse_iso(since)) if since else format_iso(now - timedelta(days=1))
        conn = self.store.conn

        all_rows = conn.execute("SELECT * FROM items").fetchall()
        hydrated: list[dict[str, Any]] = []
        for row in all_rows:
            item = self._hydrate_item(conn, row)
            if project and project not in item["projects"]:
                continue
            hydrated.append(item)

        counts = {status: 0 for status in STATUSES}
        for item in hydrated:
            counts[item["status"]] += 1

        active_claims: list[dict[str, Any]] = []
        stale_leases: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        waiting: list[dict[str, Any]] = []
        inbox_items: list[dict[str, Any]] = []
        decisions: list[dict[str, Any]] = []

        for item in sorted(
            hydrated,
            key=lambda i: (PRIORITY_RANK.get(i["priority"] or "p9", 9), IMPACT_RANK.get(i["impact"], 9), i["id"]),
        ):
            bindings = self._fetch_bindings(conn, item["id"])
            if item["status"] == "in_progress":
                observed = self.observer.observe_item(item, bindings, check_prs=check_prs)
                entry = {
                    "id": item["id"],
                    "title": item["title"],
                    "priority": item["priority"],
                    "impact": item["impact"],
                    "projects": item["projects"],
                    "claim_owner": item["claim_owner"],
                    "heartbeat_at": item["heartbeat_at"],
                    "lease_expires_at": item["lease_expires_at"],
                    "observed_workspace": observed,
                }
                if item["lease_expires_at"] and item["lease_expires_at"] <= now_iso:
                    stale_leases.append(entry)
                else:
                    active_claims.append(entry)
            elif item["status"] == "blocked":
                blocked.append(item)
                if item["blocker_kind"] == "decision":
                    decisions.append(
                        {
                            "type": "decision_blocker",
                            "id": item["id"],
                            "title": item["title"],
                            "question": item["blocker_question"],
                            "owner": item["owner"] or "justin",
                        }
                    )
            elif item["status"] == "review":
                waiting.append({**item, "wait_reason": "review_awaiting_landing_or_signoff"})
                decisions.append(
                    {
                        "type": "review_ready",
                        "id": item["id"],
                        "title": item["title"],
                        "projects": item["projects"],
                    }
                )
            elif item["status"] == "inbox":
                inbox_items.append(item)
                decisions.append(
                    {
                        "type": "inbox_triage",
                        "id": item["id"],
                        "title": item["title"],
                        "kind": item["kind"],
                        "impact": item["impact"],
                        "projects": item["projects"],
                    }
                )
            elif item["status"] == "ready" and item["defer_until"] and item["defer_until"] > now_iso:
                waiting.append({**item, "wait_reason": f"deferred_until:{item['defer_until']}"})

        ready_next = [self._hydrate_item(conn, r) for r in self._ready_rows(conn, now_iso, project=project)]

        changes_rows = conn.execute(
            """
            SELECT e.item_id, e.event_type, e.actor, e.summary, e.created_at, i.title
            FROM item_events e
            JOIN items i ON i.id = e.item_id
            WHERE e.created_at >= ?
              AND e.event_type IN ('created','triaged','closed','reopened','canceled','blocked','unblocked','review_ready')
            ORDER BY e.seq DESC
            """,
            (since_iso,),
        ).fetchall()
        changes_since: list[dict[str, Any]] = []
        allowed_ids = {i["id"] for i in hydrated}
        for r in changes_rows:
            if project and r["item_id"] not in allowed_ids:
                continue
            changes_since.append(dict(r))

        lines = [
            f"OtterFactory Task Report (since {since_iso})",
            (
                f"Summary: {counts['in_progress']} active · {counts['blocked']} blocked · "
                f"{len(waiting)} waiting · {len(ready_next)} ready · {counts['inbox']} inbox"
            ),
        ]
        if stale_leases:
            lines.append("\nStale Leases")
            for s in stale_leases:
                lines.append(f"- {s['id']} [{s['priority']}/{s['impact']}] {','.join(s['projects'])} — {s['claim_owner']} expired {s['lease_expires_at']}")
        if active_claims:
            lines.append("\nActive & Owners")
            for a in active_claims:
                lines.append(f"- {a['id']} [{a['priority']}/{a['impact']}] {','.join(a['projects'])} — {a['claim_owner']} (hb {a['heartbeat_at']})")
        if changes_since:
            lines.append("\nChanges Since Last Report")
            for ch in changes_since[:15]:
                lines.append(f"- {ch['event_type']}: {ch['item_id']} — {ch['summary']}")
        if blocked:
            lines.append("\nBlocked")
            for b in blocked:
                q = f" | Q: {b['blocker_question']}" if b["blocker_question"] else ""
                lines.append(f"- {b['id']} [{b['priority']}/{b['impact']}] {b['blocker_kind']}: {b['blocker_reason']}{q}")
        if waiting:
            lines.append("\nWaiting")
            for w in waiting:
                lines.append(f"- {w['id']} [{w['priority']}/{w['impact']}] {w['wait_reason']} — {w['title']}")
        if ready_next:
            lines.append("\nNext Ready Queue")
            for r in ready_next[:10]:
                lines.append(f"- {r['id']} [{r['priority']}/{r['impact']}] {','.join(r['projects'])} — {r['title']}")
        if decisions:
            lines.append("\nDecisions for Justin")
            for d in decisions[:15]:
                lines.append(f"- {d['type']}: {d['id']} — {d['title']}")

        return {
            "ok": True,
            "generated_at": now_iso,
            "since": since_iso,
            "counts": counts,
            "active_claims": active_claims,
            "stale_leases": stale_leases,
            "changes_since": changes_since,
            "blocked": blocked,
            "waiting": waiting,
            "ready_next": ready_next,
            "decisions_for_justin": decisions,
            "rendered_text": "\n".join(lines),
        }

    def doctor(self) -> dict[str, Any]:
        now_iso = self._now_iso()
        conn = self.store.conn
        integrity = self.store.integrity_check()
        findings: list[dict[str, Any]] = []

        if not integrity["ok"]:
            findings.append({"code": "sqlite_integrity_failed", "severity": "error", "detail": integrity})

        for rel in DAG_RELS:
            graph: dict[str, set[str]] = {}
            for r in conn.execute("SELECT src_id, dst_id FROM item_links WHERE rel = ?", (rel,)).fetchall():
                graph.setdefault(r["src_id"], set()).add(r["dst_id"])
            try:
                TopologicalSorter(graph).prepare()
            except CycleError as exc:
                findings.append(
                    {
                        "code": "dependency_cycle",
                        "severity": "error",
                        "rel": rel,
                        "cycle": list(exc.args[1]) if len(exc.args) > 1 else [],
                    }
                )

        for r in conn.execute(
            "SELECT id, claim_owner, lease_expires_at FROM items "
            "WHERE status = 'in_progress' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?",
            (now_iso,),
        ).fetchall():
            findings.append(
                {
                    "code": "stale_lease",
                    "severity": "warning",
                    "item_id": r["id"],
                    "claim_owner": r["claim_owner"],
                    "lease_expires_at": r["lease_expires_at"],
                }
            )

        findings.extend(self.observer.doctor_checks(self))
        return {
            "ok": not any(f.get("severity") == "error" for f in findings),
            "db_path": str(self.store.path),
            "integrity": integrity,
            "findings": findings,
        }
