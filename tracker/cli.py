"""Reusable JSON CLI for the standalone tracker (mountable under otter or python -m tracker)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .core import (
    BINDING_KINDS,
    BLOCKER_KINDS,
    CANCEL_REASONS,
    CLOSE_REASONS,
    IMPACTS,
    KINDS,
    LINK_RELS,
    PRIORITIES,
    PROJECT_KINDS,
    STATUSES,
    TrackerEngine,
    TrackerError,
)
from .store import SQLiteStore

ContextProvider = Callable[[argparse.Namespace], TrackerEngine]
ExtraRegistrar = Callable[[Any, argparse.ArgumentParser], None]


def _default_context_provider(args: argparse.Namespace) -> TrackerEngine:
    db_arg = getattr(args, "db", None) or os.environ.get("OTTER_TRACKER_DB")
    if not db_arg:
        raise TrackerError(
            "VALIDATION_ERROR",
            "Standalone mode requires --db <path> or OTTER_TRACKER_DB",
            exit_code=1,
        )
    return TrackerEngine(SQLiteStore(db_arg))


def _parse_meta(raw: Optional[str]) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TrackerError("VALIDATION_ERROR", f"Invalid --meta JSON: {exc}", exit_code=1) from exc
    if not isinstance(parsed, dict):
        raise TrackerError("VALIDATION_ERROR", "--meta must be a JSON object", exit_code=1)
    return parsed


def _actor(args: argparse.Namespace, default: str = "coordinator") -> str:
    return getattr(args, "actor", None) or os.environ.get("OTTER_TRACKER_ACTOR") or default


def _request_id(args: argparse.Namespace) -> Optional[str]:
    return getattr(args, "request_id", None)


def _make_common(include_defaults: bool) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    default_none = None if include_defaults else argparse.SUPPRESS
    default_false = False if include_defaults else argparse.SUPPRESS
    parser.add_argument("--db", default=default_none, help="Explicit SQLite database path")
    parser.add_argument("--json", action="store_true", default=default_false, help="Emit JSON output")
    parser.add_argument("--actor", default=default_none, help="Actor identifier (e.g. worker:t3:thr_1, coordinator, developer)")
    parser.add_argument("--request-id", default=default_none, help="Idempotency token for safe retries")
    return parser


def register_subparser(
    parent_subparsers: Any,
    name: str = "item",
    context_provider: Optional[ContextProvider] = None,
    extra_registrars: Sequence[ExtraRegistrar] = (),
) -> argparse.ArgumentParser:
    top_common = _make_common(include_defaults=True)
    sub_common = _make_common(include_defaults=False)
    group = parent_subparsers.add_parser(
        name,
        parents=[top_common],
        help="Manage canonical cross-project task items",
        description="Manage canonical cross-project task items.",
    )
    sub = group.add_subparsers(dest="item_command", required=True)

    # project
    p_proj = sub.add_parser("project", parents=[sub_common], help="Manage registered projects")
    proj_sub = p_proj.add_subparsers(dest="project_command", required=True)
    p_proj_add = proj_sub.add_parser("add", parents=[sub_common], help="Register a project slug")
    p_proj_add.add_argument("slug")
    p_proj_add.add_argument("--kind", choices=PROJECT_KINDS, default="repo")
    p_proj_add.add_argument("--local-path", default=None)
    p_proj_add.add_argument("--update", action="store_true")
    p_proj_list = proj_sub.add_parser("list", parents=[sub_common], help="List registered projects")
    p_proj_list.add_argument("--all", action="store_true")

    # add
    p_add = sub.add_parser("add", parents=[sub_common], help="File a new item into inbox")
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--kind", choices=KINDS, required=True)
    p_add.add_argument("--impact", choices=IMPACTS, default="medium")
    p_add.add_argument("--project", action="append", dest="projects", required=True)
    p_add.add_argument("--area", action="append", dest="areas", default=[])
    p_add.add_argument("--tag", action="append", dest="tags", default=[])
    p_add.add_argument("--description", default="")
    p_add.add_argument("--accept", action="append", dest="acceptance", default=[])
    p_add.add_argument("--discovered-during", default=None)
    p_add.add_argument("--dedupe-key", default=None)
    p_add.add_argument("--allow-duplicate", action="store_true")

    # dedupe
    p_dedupe = sub.add_parser("dedupe", parents=[sub_common], help="Search for duplicate candidates")
    p_dedupe.add_argument("title")
    p_dedupe.add_argument("--description", default="")
    p_dedupe.add_argument("--project", action="append", dest="projects", default=[])
    p_dedupe.add_argument("--dedupe-key", default=None)

    # triage
    p_triage = sub.add_parser("triage", parents=[sub_common], help="Triage an item (inbox -> ready)")
    p_triage.add_argument("id")
    p_triage.add_argument("--priority", choices=PRIORITIES, default=None)
    p_triage.add_argument("--owner", default=None)
    p_triage.add_argument("--kind", choices=KINDS, default=None)
    p_triage.add_argument("--impact", choices=IMPACTS, default=None)
    p_triage.add_argument("--project", action="append", dest="projects", default=None)
    p_triage.add_argument("--area", action="append", dest="areas", default=[])
    p_triage.add_argument("--add-tag", action="append", dest="add_tags", default=[])
    p_triage.add_argument("--remove-tag", action="append", dest="remove_tags", default=[])
    p_triage.add_argument("--accept", action="append", dest="acceptance", default=None)
    p_triage.add_argument("--defer-until", default=None)
    p_triage.add_argument("--clear-defer", action="store_true")
    p_triage.add_argument("--expect-version", type=int, default=None)

    # edit
    p_edit = sub.add_parser("edit", parents=[sub_common], help="Edit item metadata")
    p_edit.add_argument("id")
    p_edit.add_argument("--title", default=None)
    p_edit.add_argument("--description", default=None)
    p_edit.add_argument("--kind", choices=KINDS, default=None)
    p_edit.add_argument("--impact", choices=IMPACTS, default=None)
    p_edit.add_argument("--owner", default=None)
    p_edit.add_argument("--project", action="append", dest="projects", default=None)
    p_edit.add_argument("--area", action="append", dest="areas", default=[])
    p_edit.add_argument("--add-tag", action="append", dest="add_tags", default=[])
    p_edit.add_argument("--remove-tag", action="append", dest="remove_tags", default=[])
    p_edit.add_argument("--accept", action="append", dest="acceptance", default=None)
    p_edit.add_argument("--expect-version", type=int, default=None)

    # defer
    p_defer = sub.add_parser("defer", parents=[sub_common], help="Defer or undefer an item")
    p_defer.add_argument("id")
    p_defer.add_argument("--until", default=None)
    p_defer.add_argument("--clear", action="store_true")
    p_defer.add_argument("--expect-version", type=int, default=None)

    # ready / list / show / context
    p_ready = sub.add_parser("ready", parents=[sub_common], help="List claimable ready items")
    p_ready.add_argument("--project", default=None)
    p_ready.add_argument("--tag", default=None)
    p_ready.add_argument("--limit", type=int, default=None)

    p_list = sub.add_parser("list", parents=[sub_common], help="List items with filters")
    p_list.add_argument("--status", choices=STATUSES, default=None)
    p_list.add_argument("--project", default=None)
    p_list.add_argument("--kind", choices=KINDS, default=None)
    p_list.add_argument("--impact", choices=IMPACTS, default=None)
    p_list.add_argument("--priority", choices=PRIORITIES, default=None)
    p_list.add_argument("--tag", default=None)
    p_list.add_argument("--owner", default=None)
    p_list.add_argument("--claim-owner", default=None)
    p_list.add_argument("--workdirectory", default=None)
    p_list.add_argument("--all", action="store_true", help="Include done and canceled items")
    p_list.add_argument("--limit", type=int, default=None)

    p_show = sub.add_parser("show", parents=[sub_common], help="Show full item details and events")
    p_show.add_argument("id")
    p_show.add_argument("--check-prs", action="store_true")

    p_ctx = sub.add_parser("context", parents=[sub_common], help="Compact resume packet for an item")
    p_ctx.add_argument("id")
    p_ctx.add_argument("--events", type=int, default=8)
    p_ctx.add_argument("--check-prs", action="store_true")

    # claim / heartbeat / release / reclaim / handoff
    p_claim = sub.add_parser("claim", parents=[sub_common], help="Atomically claim a ready item")
    p_claim.add_argument("id", nargs="?", default=None)
    p_claim.add_argument("--next", action="store_true", dest="next_ready")
    p_claim.add_argument("--project", default=None)
    p_claim.add_argument("--session", default=None)
    p_claim.add_argument("--lease", default="2h")

    p_hb = sub.add_parser("heartbeat", parents=[sub_common], help="Refresh claim lease")
    p_hb.add_argument("id")
    p_hb.add_argument("--lease", default="2h")

    p_rel = sub.add_parser("release", parents=[sub_common], help="Release an active claim back to ready")
    p_rel.add_argument("id")
    p_rel.add_argument("--reason", default="released")
    p_rel.add_argument("--force", action="store_true")

    p_rec = sub.add_parser("reclaim", parents=[sub_common], help="Reclaim an expired lease")
    p_rec.add_argument("id")
    p_rec.add_argument("--reason", required=True)
    p_rec.add_argument("--session", default=None)
    p_rec.add_argument("--lease", default="2h")

    p_ho = sub.add_parser("handoff", parents=[sub_common], help="Hand off an in_progress item")
    p_ho.add_argument("id")
    p_ho.add_argument("--to", required=True)
    p_ho.add_argument("--summary", required=True)
    p_ho.add_argument("--next-step", default="")
    p_ho.add_argument("--lease", default="2h")

    # note / block / unblock
    p_note = sub.add_parser("note", parents=[sub_common], help="Post a milestone progress note")
    p_note.add_argument("id")
    p_note.add_argument("--summary", required=True)
    p_note.add_argument("--meta", default=None)

    p_block = sub.add_parser("block", parents=[sub_common], help="Mark an item blocked")
    p_block.add_argument("id")
    p_block.add_argument("--kind", choices=BLOCKER_KINDS, required=True)
    p_block.add_argument("--reason", required=True)
    p_block.add_argument("--question", default=None)
    p_block.add_argument("--depends-on", default=None)

    p_unblock = sub.add_parser("unblock", parents=[sub_common], help="Unblock a blocked item")
    p_unblock.add_argument("id")
    p_unblock.add_argument("--summary", default="Unblocked")
    p_unblock.add_argument("--keep-claim", action="store_true")
    p_unblock.add_argument("--lease", default="2h")

    # link / unlink / bind
    p_link = sub.add_parser("link", parents=[sub_common], help="Create a typed link between items")
    p_link.add_argument("src_id")
    p_link.add_argument("rel", choices=LINK_RELS)
    p_link.add_argument("dst_id")
    p_link.add_argument("--note", default=None)

    p_unlink = sub.add_parser("unlink", parents=[sub_common], help="Remove a typed link")
    p_unlink.add_argument("src_id")
    p_unlink.add_argument("rel", choices=LINK_RELS)
    p_unlink.add_argument("dst_id")

    p_bind = sub.add_parser("bind", parents=[sub_common], help="Attach a durable binding to an item")
    p_bind.add_argument("id")
    p_bind.add_argument("--kind", choices=BINDING_KINDS, required=True)
    p_bind.add_argument("--ref", required=True)
    p_bind.add_argument("--binding-key", default=None)
    p_bind.add_argument("--project", default=None)
    p_bind.add_argument("--meta", default=None)

    # review / close / reopen / cancel
    p_rev = sub.add_parser("review", parents=[sub_common], help="Move item to review with evidence")
    p_rev.add_argument("id")
    p_rev.add_argument("--evidence", required=True)
    p_rev.add_argument("--meta", default=None)

    p_close = sub.add_parser("close", parents=[sub_common], help="Close item with verified evidence")
    p_close.add_argument("id")
    p_close.add_argument("--reason", choices=CLOSE_REASONS, required=True)
    p_close.add_argument("--evidence", required=True)
    p_close.add_argument("--verified-by", default=None, help="Record who verified the evidence")
    p_close.add_argument("--meta", default=None)

    p_reopen = sub.add_parser("reopen", parents=[sub_common], help="Reopen a done/canceled/review item")
    p_reopen.add_argument("id")
    p_reopen.add_argument("--reason", required=True)
    p_reopen.add_argument("--claim", action="store_true")
    p_reopen.add_argument("--lease", default="2h")

    p_cancel = sub.add_parser("cancel", parents=[sub_common], help="Cancel an item")
    p_cancel.add_argument("id")
    p_cancel.add_argument("--reason", choices=CANCEL_REASONS, required=True)
    p_cancel.add_argument("--duplicate-of", default=None)
    p_cancel.add_argument("--note", default="")

    # report / doctor / export / import / backup
    p_rep = sub.add_parser("report", parents=[sub_common], help="Cross-project coordinator report")
    p_rep.add_argument("--since", default=None)
    p_rep.add_argument("--project", default=None)
    p_rep.add_argument("--check-prs", action="store_true")

    sub.add_parser("doctor", parents=[sub_common], help="Check store integrity, cycles, and bindings")

    p_exp = sub.add_parser("export", parents=[sub_common], help="Export deterministic JSONL")
    p_exp.add_argument("--out", default=None)

    p_imp = sub.add_parser("import", parents=[sub_common], help="Import JSONL into the store")
    p_imp.add_argument("path")
    p_imp.add_argument("--clear", action="store_true")

    p_bak = sub.add_parser("backup", parents=[sub_common], help="Hot SQLite backup + JSONL snapshot")
    p_bak.add_argument("dest", nargs="?", default=None)

    for registrar in extra_registrars:
        registrar(sub, sub_common)

    group.set_defaults(_tracker_provider=context_provider or _default_context_provider)
    return group


def dispatch(
    args: argparse.Namespace,
    context_provider: Optional[ContextProvider] = None,
    extra_handlers: Optional[dict[str, Callable[[TrackerEngine, argparse.Namespace], dict[str, Any]]]] = None,
) -> dict[str, Any]:
    provider = context_provider or getattr(args, "_tracker_provider", _default_context_provider)
    engine = provider(args)
    try:
        cmd = args.item_command
        if extra_handlers and cmd in extra_handlers:
            return extra_handlers[cmd](engine, args)
        if cmd == "project":
            if args.project_command == "add":
                return engine.add_project(
                    args.slug,
                    kind=args.kind,
                    local_path=args.local_path,
                    update_existing=args.update,
                )
            return engine.list_projects(include_inactive=args.all)
        if cmd == "add":
            return engine.add_item(
                title=args.title,
                kind=args.kind,
                impact=args.impact,
                projects=args.projects,
                areas=args.areas,
                tags=args.tags,
                description=args.description,
                acceptance_criteria=args.acceptance,
                discovered_during=args.discovered_during,
                dedupe_key=args.dedupe_key,
                allow_duplicate=args.allow_duplicate,
                actor=_actor(args, default="unknown"),
                request_id=_request_id(args),
            )
        if cmd == "dedupe":
            return engine.dedupe(
                title=args.title,
                description=args.description,
                projects=args.projects,
                dedupe_key=args.dedupe_key,
            )
        if cmd == "triage":
            return engine.triage_item(
                item_id=args.id,
                priority=args.priority,
                owner=args.owner,
                kind=args.kind,
                impact=args.impact,
                projects=args.projects,
                areas=args.areas,
                add_tags=args.add_tags,
                remove_tags=args.remove_tags,
                acceptance_criteria=args.acceptance,
                defer_until=args.defer_until,
                clear_defer=args.clear_defer,
                expect_version=args.expect_version,
                actor=_actor(args, default="coordinator"),
                request_id=_request_id(args),
            )
        if cmd == "edit":
            return engine.edit_item(
                item_id=args.id,
                title=args.title,
                description=args.description,
                kind=args.kind,
                impact=args.impact,
                owner=args.owner,
                projects=args.projects,
                areas=args.areas,
                add_tags=args.add_tags,
                remove_tags=args.remove_tags,
                acceptance_criteria=args.acceptance,
                expect_version=args.expect_version,
                actor=_actor(args, default="coordinator"),
                request_id=_request_id(args),
            )
        if cmd == "defer":
            return engine.defer_item(
                item_id=args.id,
                until=args.until,
                clear=args.clear,
                expect_version=args.expect_version,
                actor=_actor(args, default="coordinator"),
                request_id=_request_id(args),
            )
        if cmd == "ready":
            return engine.ready_items(project=args.project, tag=args.tag, limit=args.limit)
        if cmd == "list":
            return engine.list_items(
                status=args.status,
                project=args.project,
                kind=args.kind,
                impact=args.impact,
                priority=args.priority,
                tag=args.tag,
                owner=args.owner,
                claim_owner=args.claim_owner,
                workdirectory=args.workdirectory,
                include_closed=args.all,
                limit=args.limit,
            )
        if cmd == "show":
            return engine.show_item(args.id, check_prs=args.check_prs)
        if cmd == "context":
            return engine.context_packet(args.id, event_limit=args.events, check_prs=args.check_prs)
        if cmd == "claim":
            return engine.claim_item(
                item_id=args.id,
                next_ready=args.next_ready,
                project=args.project,
                actor=_actor(args, default="unknown"),
                session=args.session,
                lease=args.lease,
                request_id=_request_id(args),
            )
        if cmd == "heartbeat":
            return engine.heartbeat_item(
                item_id=args.id,
                actor=_actor(args, default="unknown"),
                lease=args.lease,
            )
        if cmd == "release":
            return engine.release_item(
                item_id=args.id,
                actor=_actor(args, default="unknown"),
                reason=args.reason,
                force=args.force,
                request_id=_request_id(args),
            )
        if cmd == "reclaim":
            return engine.reclaim_item(
                item_id=args.id,
                actor=_actor(args, default="unknown"),
                reason=args.reason,
                session=args.session,
                lease=args.lease,
                request_id=_request_id(args),
            )
        if cmd == "handoff":
            return engine.handoff_item(
                item_id=args.id,
                to_actor=args.to,
                summary=args.summary,
                next_step=args.next_step,
                lease=args.lease,
                actor=_actor(args, default="unknown"),
                request_id=_request_id(args),
            )
        if cmd == "note":
            return engine.add_note(
                item_id=args.id,
                summary=args.summary,
                actor=_actor(args, default="unknown"),
                payload=_parse_meta(args.meta),
                request_id=_request_id(args),
            )
        if cmd == "block":
            return engine.block_item(
                item_id=args.id,
                blocker_kind=args.kind,
                reason=args.reason,
                question=args.question,
                depends_on=args.depends_on,
                actor=_actor(args, default="unknown"),
                request_id=_request_id(args),
            )
        if cmd == "unblock":
            return engine.unblock_item(
                item_id=args.id,
                summary=args.summary,
                keep_claim=args.keep_claim,
                lease=args.lease,
                actor=_actor(args, default="unknown"),
                request_id=_request_id(args),
            )
        if cmd == "link":
            return engine.link_items(
                src_id=args.src_id,
                rel=args.rel,
                dst_id=args.dst_id,
                note=args.note,
                actor=_actor(args, default="unknown"),
                request_id=_request_id(args),
            )
        if cmd == "unlink":
            return engine.unlink_items(
                src_id=args.src_id,
                rel=args.rel,
                dst_id=args.dst_id,
                actor=_actor(args, default="unknown"),
            )
        if cmd == "bind":
            return engine.bind_item(
                item_id=args.id,
                kind=args.kind,
                ref=args.ref,
                binding_key=args.binding_key,
                project=args.project,
                meta=_parse_meta(args.meta),
                actor=_actor(args, default="unknown"),
                request_id=_request_id(args),
            )
        if cmd == "review":
            return engine.review_item(
                item_id=args.id,
                evidence=args.evidence,
                actor=_actor(args, default="unknown"),
                meta=_parse_meta(args.meta),
                request_id=_request_id(args),
            )
        if cmd == "close":
            return engine.close_item(
                item_id=args.id,
                reason=args.reason,
                evidence=args.evidence,
                verified_by=args.verified_by,
                meta=_parse_meta(args.meta),
                actor=_actor(args, default="coordinator"),
                request_id=_request_id(args),
            )
        if cmd == "reopen":
            return engine.reopen_item(
                item_id=args.id,
                reason=args.reason,
                claim=args.claim,
                lease=args.lease,
                actor=_actor(args, default="coordinator"),
                request_id=_request_id(args),
            )
        if cmd == "cancel":
            return engine.cancel_item(
                item_id=args.id,
                reason=args.reason,
                duplicate_of=args.duplicate_of,
                note=args.note,
                actor=_actor(args, default="coordinator"),
                request_id=_request_id(args),
            )
        if cmd == "report":
            return engine.report(
                since=args.since,
                project=args.project,
                check_prs=args.check_prs,
            )
        if cmd == "doctor":
            return engine.doctor()
        if cmd == "export":
            if args.out:
                engine.store.export_jsonl(args.out)
                return {"ok": True, "path": str(Path(args.out).expanduser())}
            records = engine.store.export_records()
            return {"ok": True, "records": records, "count": len(records)}
        if cmd == "import":
            path = Path(args.path).expanduser()
            counts = engine.store.import_jsonl(
                path.read_text(encoding="utf-8").splitlines(),
                clear=args.clear,
            )
            return {"ok": True, "imported": counts}
        if cmd == "backup":
            if args.dest:
                dest = Path(args.dest).expanduser()
            else:
                stamp = engine._now_iso().replace(":", "").replace("-", "")
                dest = engine.store.path.parent / "backups" / f"tracker-{stamp}.db"
            return {"ok": True, "backup": engine.store.backup(dest)}
        raise TrackerError("VALIDATION_ERROR", f"Unknown command: {cmd!r}", exit_code=1)
    finally:
        engine.store.close()


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Standalone OtterFactory task tracker")
    commands = parser.add_subparsers(dest="command", required=True)
    register_subparser(commands, name="item", context_provider=_default_context_provider)
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or raw[0] not in ("item", "-h", "--help"):
        raw = ["item", *raw]
    args = parser.parse_args(raw)
    try:
        result = dispatch(args, context_provider=_default_context_provider)
        print(json.dumps(result, indent=2))
        if result.get("ok") is False:
            sys.exit(1)
    except TrackerError as exc:
        print(json.dumps(exc.to_dict(), indent=2))
        sys.exit(exc.exit_code)
