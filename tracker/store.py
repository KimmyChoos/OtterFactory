"""SQLite storage backend seam (WAL, FTS5 dedupe, backup, deterministic JSONL)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence

SCHEMA_VERSION = 1

STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "when",
        "add",
        "fix",
        "update",
        "item",
        "task",
        "bug",
        "feature",
    }
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
  slug       TEXT PRIMARY KEY,
  kind       TEXT NOT NULL CHECK (kind IN ('repo','folder','infra','workspace')),
  local_path TEXT,
  active     INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
  id                  TEXT PRIMARY KEY,
  title               TEXT NOT NULL,
  description         TEXT NOT NULL DEFAULT '',
  kind                TEXT NOT NULL CHECK (kind IN ('bug','feature','improvement','chore','spike')),
  status              TEXT NOT NULL CHECK (status IN ('inbox','ready','in_progress','blocked','review','done','canceled')),
  impact              TEXT NOT NULL CHECK (impact IN ('critical','high','medium','low')),
  priority            TEXT CHECK (priority IN ('p0','p1','p2','p3')),
  owner               TEXT,
  acceptance_criteria TEXT NOT NULL DEFAULT '[]',
  defer_until         TEXT,
  blocker_kind        TEXT CHECK (blocker_kind IN ('decision','external','dependency')),
  blocker_reason      TEXT,
  blocker_question    TEXT,
  claim_owner         TEXT,
  claim_session       TEXT,
  claimed_at          TEXT,
  heartbeat_at        TEXT,
  lease_expires_at    TEXT,
  dedupe_key          TEXT UNIQUE,
  reopen_count        INTEGER NOT NULL DEFAULT 0,
  close_reason        TEXT,
  version             INTEGER NOT NULL DEFAULT 1,
  created_by          TEXT NOT NULL,
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL,
  triaged_at          TEXT,
  closed_at           TEXT
);

CREATE TABLE IF NOT EXISTS item_projects (
  item_id    TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  project    TEXT NOT NULL REFERENCES projects(slug),
  is_primary INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (item_id, project)
);

CREATE TABLE IF NOT EXISTS item_tags (
  item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  tag     TEXT NOT NULL,
  PRIMARY KEY (item_id, tag)
);

CREATE TABLE IF NOT EXISTS item_links (
  src_id     TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  rel        TEXT NOT NULL CHECK (rel IN ('depends_on','discovered_during','parent_of','relates_to','duplicates','supersedes')),
  dst_id     TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  note       TEXT,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (src_id, rel, dst_id),
  CHECK (src_id != dst_id)
);

CREATE TABLE IF NOT EXISTS item_bindings (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id     TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  binding_key TEXT NOT NULL UNIQUE,
  kind        TEXT NOT NULL CHECK (kind IN ('workdirectory','t3_thread','branch','pr','commit','evidence','external_ref')),
  project     TEXT,
  ref         TEXT NOT NULL,
  meta_json   TEXT NOT NULL DEFAULT '{}',
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_events (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id    TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  event_type TEXT NOT NULL,
  actor      TEXT NOT NULL,
  request_id TEXT,
  summary    TEXT NOT NULL,
  payload    TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_events_request
  ON item_events(actor, request_id) WHERE request_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS request_log (
  actor         TEXT NOT NULL,
  request_id    TEXT NOT NULL,
  command       TEXT NOT NULL,
  item_id       TEXT,
  response_json TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  PRIMARY KEY (actor, request_id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
  item_id UNINDEXED,
  title,
  description,
  projects,
  tags,
  tokenize = 'porter unicode61'
);
"""


def _tokenize(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]{2,}", text.lower())
    filtered = [tok for tok in tokens if tok not in STOPWORDS]
    return filtered or tokens


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _make_busy_error(exc: sqlite3.OperationalError) -> Exception:
    from .core import TrackerError

    return TrackerError(
        "STORE_BUSY",
        f"Tracker database is busy; retry shortly ({exc})",
        exit_code=4,
    )


class SQLiteStore:
    """Thread- and multi-process-safe SQLite store using WAL + BEGIN IMMEDIATE."""

    def __init__(self, db_path: str | Path, busy_timeout_ms: int = 5000) -> None:
        self.path = Path(db_path).expanduser()
        self.busy_timeout_ms = busy_timeout_ms
        self._conn = self._open()
        self.ensure_schema()

    def _open(self) -> sqlite3.Connection:
        old_umask = os.umask(0o077)
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.path),
                timeout=max(self.busy_timeout_ms / 1000.0, 0.1),
                isolation_level=None,
            )
        except sqlite3.OperationalError as exc:
            if _is_busy_error(exc):
                raise _make_busy_error(exc) from exc
            raise
        finally:
            os.umask(old_umask)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")
        except sqlite3.OperationalError as exc:
            conn.close()
            if _is_busy_error(exc):
                raise _make_busy_error(exc) from exc
            raise
        return conn

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SQLiteStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if _is_busy_error(exc):
                raise _make_busy_error(exc) from exc
            raise
        try:
            yield self._conn
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    @contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        yield self._conn

    def ensure_schema(self) -> None:
        current = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if current >= SCHEMA_VERSION:
            return
        with self.write_tx() as conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current == 0:
                for statement in SCHEMA_SQL.split(";"):
                    stmt = statement.strip()
                    if stmt:
                        conn.execute(stmt)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif current > SCHEMA_VERSION:
                from .core import TrackerError

                raise TrackerError(
                    "SCHEMA_VERSION_UNSUPPORTED",
                    f"Database schema v{current} is newer than supported v{SCHEMA_VERSION}",
                    exit_code=1,
                )

    def sync_fts(self, conn: sqlite3.Connection, item_id: str) -> None:
        conn.execute("DELETE FROM items_fts WHERE item_id = ?", (item_id,))
        row = conn.execute(
            "SELECT id, title, description FROM items WHERE id = ?", (item_id,)
        ).fetchone()
        if row is None:
            return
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
        conn.execute(
            "INSERT INTO items_fts (item_id, title, description, projects, tags) VALUES (?, ?, ?, ?, ?)",
            (row["id"], row["title"], row["description"], " ".join(projects), " ".join(tags)),
        )

    def find_duplicates(
        self,
        conn: sqlite3.Connection,
        title: str,
        description: str = "",
        projects: Sequence[str] = (),
        dedupe_key: Optional[str] = None,
        exclude_id: Optional[str] = None,
        cutoff_iso: str = "",
        threshold: float = 0.55,
    ) -> list[dict[str, Any]]:
        matches: dict[str, dict[str, Any]] = {}

        if dedupe_key:
            row = conn.execute(
                "SELECT id, title, status, priority, closed_at FROM items WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
            if row is not None and row["id"] != exclude_id:
                matches[row["id"]] = {
                    "id": row["id"],
                    "title": row["title"],
                    "status": row["status"],
                    "priority": row["priority"],
                    "score": 1.0,
                    "match_type": "dedupe_key",
                }

        title_tokens = set(_tokenize(title))
        if not title_tokens:
            return list(matches.values())

        candidate_ids: set[str] = set()
        fts_terms = sorted(title_tokens)[:12]
        fts_query = " OR ".join(f'"{term}"' for term in fts_terms)
        for row in conn.execute(
            "SELECT item_id FROM items_fts WHERE items_fts MATCH ? LIMIT 50",
            (fts_query,),
        ).fetchall():
            candidate_ids.add(row["item_id"])

        project_set = {p for p in projects if p}
        if project_set:
            placeholders = ",".join("?" for _ in project_set)
            for row in conn.execute(
                f"""
                SELECT DISTINCT ip.item_id
                FROM item_projects ip
                JOIN items i ON i.id = ip.item_id
                WHERE ip.project IN ({placeholders})
                  AND i.status != 'canceled'
                  AND (i.status != 'done' OR (i.closed_at IS NOT NULL AND i.closed_at >= ?))
                LIMIT 100
                """,
                (*sorted(project_set), cutoff_iso),
            ).fetchall():
                candidate_ids.add(row["item_id"])

        if exclude_id:
            candidate_ids.discard(exclude_id)

        if not candidate_ids:
            return sorted(matches.values(), key=lambda m: (-m["score"], m["id"]))

        desc_tokens = set(_tokenize(description)) if description else set()
        placeholders = ",".join("?" for _ in candidate_ids)
        rows = conn.execute(
            f"""
            SELECT id, title, description, status, priority, closed_at
            FROM items
            WHERE id IN ({placeholders})
              AND status != 'canceled'
              AND (status != 'done' OR (closed_at IS NOT NULL AND closed_at >= ?))
            """,
            (*sorted(candidate_ids), cutoff_iso),
        ).fetchall()

        for row in rows:
            cid = row["id"]
            if cid in matches:
                continue
            cand_title_tokens = set(_tokenize(row["title"]))
            if not cand_title_tokens:
                continue
            overlap = len(title_tokens & cand_title_tokens)
            score = (2.0 * overlap) / (len(title_tokens) + len(cand_title_tokens))

            cand_projects = {
                r["project"]
                for r in conn.execute(
                    "SELECT project FROM item_projects WHERE item_id = ?", (cid,)
                ).fetchall()
            }
            if project_set and (project_set & cand_projects):
                score = min(0.99, score + 0.10)

            if desc_tokens and row["description"]:
                cand_desc_tokens = set(_tokenize(row["description"]))
                if cand_desc_tokens:
                    desc_overlap = len(desc_tokens & cand_desc_tokens)
                    desc_dice = (2.0 * desc_overlap) / (len(desc_tokens) + len(cand_desc_tokens))
                    if desc_dice >= 0.4:
                        score = min(0.99, score + 0.08)

            score = round(score, 2)
            if score >= threshold:
                matches[cid] = {
                    "id": cid,
                    "title": row["title"],
                    "status": row["status"],
                    "priority": row["priority"],
                    "score": score,
                    "match_type": "similarity",
                }

        return sorted(matches.values(), key=lambda m: (-m["score"], m["id"]))

    def integrity_check(self) -> dict[str, Any]:
        integrity_rows = [
            row[0] for row in self._conn.execute("PRAGMA integrity_check").fetchall()
        ]
        fk_rows = [dict(row) for row in self._conn.execute("PRAGMA foreign_key_check").fetchall()]
        return {
            "ok": integrity_rows == ["ok"] and not fk_rows,
            "integrity": integrity_rows,
            "foreign_keys": fk_rows,
        }

    def export_records(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for row in self._conn.execute(
            "SELECT slug, kind, local_path, active, created_at FROM projects ORDER BY slug"
        ).fetchall():
            rec = dict(row)
            rec["record_type"] = "project"
            records.append(rec)

        for row in self._conn.execute("SELECT * FROM items ORDER BY id").fetchall():
            rec = dict(row)
            item_id = rec["id"]
            rec["acceptance_criteria"] = json.loads(rec["acceptance_criteria"])
            rec["projects"] = [
                {"project": p["project"], "is_primary": bool(p["is_primary"])}
                for p in self._conn.execute(
                    "SELECT project, is_primary FROM item_projects WHERE item_id = ? ORDER BY is_primary DESC, project",
                    (item_id,),
                ).fetchall()
            ]
            rec["tags"] = [
                t["tag"]
                for t in self._conn.execute(
                    "SELECT tag FROM item_tags WHERE item_id = ? ORDER BY tag",
                    (item_id,),
                ).fetchall()
            ]
            rec["record_type"] = "item"
            records.append(rec)

        for row in self._conn.execute(
            "SELECT src_id, rel, dst_id, note, created_by, created_at FROM item_links ORDER BY src_id, rel, dst_id"
        ).fetchall():
            rec = dict(row)
            rec["record_type"] = "link"
            records.append(rec)

        for row in self._conn.execute(
            "SELECT id, item_id, binding_key, kind, project, ref, meta_json, created_at, updated_at "
            "FROM item_bindings ORDER BY id"
        ).fetchall():
            rec = dict(row)
            rec["meta_json"] = json.loads(rec["meta_json"])
            rec["record_type"] = "binding"
            records.append(rec)

        for row in self._conn.execute(
            "SELECT seq, item_id, event_type, actor, request_id, summary, payload, created_at "
            "FROM item_events ORDER BY seq"
        ).fetchall():
            rec = dict(row)
            rec["payload"] = json.loads(rec["payload"])
            rec["record_type"] = "event"
            records.append(rec)

        return records

    def export_jsonl(self, dest_path: Optional[str | Path] = None) -> str:
        lines = [
            json.dumps(record, sort_keys=True, ensure_ascii=False)
            for record in self.export_records()
        ]
        text = "\n".join(lines) + ("\n" if lines else "")
        if dest_path is not None:
            dest = Path(dest_path).expanduser()
            old_umask = os.umask(0o077)
            try:
                dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                tmp = dest.with_suffix(dest.suffix + ".tmp")
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(dest)
            finally:
                os.umask(old_umask)
        return text

    def import_jsonl(self, lines: Sequence[str] | Iterator[str], clear: bool = False) -> dict[str, int]:
        from .core import TrackerError

        counts = {"projects": 0, "items": 0, "links": 0, "bindings": 0, "events": 0}
        records = [json.loads(line) for line in lines if line.strip()]
        with self.write_tx() as conn:
            existing = int(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0])
            if existing and not clear:
                raise TrackerError(
                    "IMPORT_TARGET_NOT_EMPTY",
                    f"Target store already has {existing} items; pass --clear to replace",
                    exit_code=3,
                )
            if clear:
                for table in (
                    "request_log",
                    "item_events",
                    "item_bindings",
                    "item_links",
                    "item_tags",
                    "item_projects",
                    "items_fts",
                    "items",
                    "projects",
                ):
                    conn.execute(f"DELETE FROM {table}")

            order = {"project": 0, "item": 1, "link": 2, "binding": 3, "event": 4}
            for rec in sorted(records, key=lambda r: order.get(r.get("record_type", ""), 9)):
                rtype = rec.get("record_type")
                if rtype == "project":
                    conn.execute(
                        "INSERT INTO projects (slug, kind, local_path, active, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            rec["slug"],
                            rec["kind"],
                            rec.get("local_path"),
                            int(rec.get("active", 1)),
                            rec["created_at"],
                        ),
                    )
                    counts["projects"] += 1
                elif rtype == "item":
                    conn.execute(
                        """
                        INSERT INTO items (
                          id, title, description, kind, status, impact, priority, owner,
                          acceptance_criteria, defer_until, blocker_kind, blocker_reason,
                          blocker_question, claim_owner, claim_session, claimed_at,
                          heartbeat_at, lease_expires_at, dedupe_key, reopen_count,
                          close_reason, version, created_by, created_at, updated_at,
                          triaged_at, closed_at
                        ) VALUES (
                          ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        (
                            rec["id"],
                            rec["title"],
                            rec.get("description", ""),
                            rec["kind"],
                            rec["status"],
                            rec["impact"],
                            rec.get("priority"),
                            rec.get("owner"),
                            json.dumps(rec.get("acceptance_criteria", [])),
                            rec.get("defer_until"),
                            rec.get("blocker_kind"),
                            rec.get("blocker_reason"),
                            rec.get("blocker_question"),
                            rec.get("claim_owner"),
                            rec.get("claim_session"),
                            rec.get("claimed_at"),
                            rec.get("heartbeat_at"),
                            rec.get("lease_expires_at"),
                            rec.get("dedupe_key"),
                            int(rec.get("reopen_count", 0)),
                            rec.get("close_reason"),
                            int(rec.get("version", 1)),
                            rec["created_by"],
                            rec["created_at"],
                            rec["updated_at"],
                            rec.get("triaged_at"),
                            rec.get("closed_at"),
                        ),
                    )
                    for proj in rec.get("projects", []):
                        conn.execute(
                            "INSERT INTO item_projects (item_id, project, is_primary) VALUES (?, ?, ?)",
                            (rec["id"], proj["project"], int(bool(proj.get("is_primary")))),
                        )
                    for tag in rec.get("tags", []):
                        conn.execute(
                            "INSERT INTO item_tags (item_id, tag) VALUES (?, ?)",
                            (rec["id"], tag),
                        )
                    self.sync_fts(conn, rec["id"])
                    counts["items"] += 1
                elif rtype == "link":
                    conn.execute(
                        "INSERT INTO item_links (src_id, rel, dst_id, note, created_by, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            rec["src_id"],
                            rec["rel"],
                            rec["dst_id"],
                            rec.get("note"),
                            rec["created_by"],
                            rec["created_at"],
                        ),
                    )
                    counts["links"] += 1
                elif rtype == "binding":
                    conn.execute(
                        "INSERT INTO item_bindings (id, item_id, binding_key, kind, project, ref, meta_json, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            rec["id"],
                            rec["item_id"],
                            rec["binding_key"],
                            rec["kind"],
                            rec.get("project"),
                            rec["ref"],
                            json.dumps(rec.get("meta_json", {}), sort_keys=True),
                            rec["created_at"],
                            rec["updated_at"],
                        ),
                    )
                    counts["bindings"] += 1
                elif rtype == "event":
                    conn.execute(
                        "INSERT INTO item_events (seq, item_id, event_type, actor, request_id, summary, payload, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            rec["seq"],
                            rec["item_id"],
                            rec["event_type"],
                            rec["actor"],
                            rec.get("request_id"),
                            rec["summary"],
                            json.dumps(rec.get("payload", {}), sort_keys=True),
                            rec["created_at"],
                        ),
                    )
                    counts["events"] += 1
                else:
                    raise TrackerError(
                        "VALIDATION_ERROR",
                        f"Unknown JSONL record_type: {rtype!r}",
                        exit_code=1,
                    )

            for table, col in (("item_bindings", "id"), ("item_events", "seq")):
                max_val = conn.execute(f"SELECT COALESCE(MAX({col}), 0) FROM {table}").fetchone()[0]
                if max_val:
                    row = conn.execute(
                        "SELECT 1 FROM sqlite_sequence WHERE name = ?", (table,)
                    ).fetchone()
                    if row:
                        conn.execute(
                            "UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (max_val, table)
                        )
                    else:
                        conn.execute(
                            "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, max_val)
                        )

        return counts

    def backup(self, dest_db_path: str | Path) -> dict[str, str]:
        dest = Path(dest_db_path).expanduser()
        old_umask = os.umask(0o077)
        try:
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp_db = dest.with_suffix(dest.suffix + ".tmp")
            if tmp_db.exists():
                tmp_db.unlink()
            dst_conn = sqlite3.connect(str(tmp_db))
            try:
                self._conn.backup(dst_conn)
            finally:
                dst_conn.close()
            tmp_db.replace(dest)
        finally:
            os.umask(old_umask)
        jsonl_path = dest.with_suffix(".jsonl")
        self.export_jsonl(jsonl_path)
        return {"db": str(dest), "jsonl": str(jsonl_path)}
