---
name: task-tracker
description: Manage canonical cross-project development items (bugs, features, improvements, chores, spikes) inside OtterFactory. Use for finding ready work, atomic claiming, progress notes, filing discovered bugs, triage, reporting, and recovery.
---

# OtterFactory Task Tracker

Run `./otter item ...` from the main OtterFactory checkout (`.` at factory root, `../..` from a workdirectory root, `../../..` from a linked repo checkout inside a workdirectory). Never run `./otter item` from inside a linked `OtterFactory` worktree without `--db <sandbox.db>` (or `OTTER_TRACKER_DB`) — the CLI exits `4` (`NESTED_WORKTREE_STORE_REFUSED`) to prevent split-brain databases.

The tracker is canonical for *what work exists, its triage, ownership, dependencies, and evidence*. It does not replace opt-in workflows: keep ordinary coding unchanged unless asked, and require explicit requests before running `./otter create` ([using-otterfactory](../using-otterfactory/SKILL.md)), landing/merging PRs ([land-prs](../land-prs/SKILL.md)), or archiving/cleaning up ([workdirectory-cleanup](../workdirectory-cleanup/SKILL.md)).

## When to Use & When to Update

- Use when starting, resuming, triaging, reporting on, or completing tracked development items — with or without an OtterFactory workdirectory.
- **Update on meaningful transitions only:** claim/release/handoff, key milestone (reproduction found, tests passing, PR opened), scope discovery, blocker, review handoff, and verified close.
- **Do not spam** per-command logs or dump raw diffs into tracker notes. Put ephemeral scratch thoughts in `notes.md` and durable repo conventions in `AGENTS.md`.
- Always pass `--json` (output is already JSON) and, on mutating calls you might retry, pass `--request-id <unique-token>` so retries return `"replayed": true` safely.

## Worker Runbook

1. **Prime context before editing.** On session start or after context compaction, read the live item, observed Git state, acceptance criteria, and recent events:
   ```sh
   ../../../otter item context <ITEM_ID> --json
   ```
2. **Find & atomically claim ready work.** Pick only triaged, unblocked items (`status=ready`, all `depends_on` done). Never skip claiming:
   ```sh
   ../../../otter item ready --project <PROJECT> --json
   ../../../otter item claim <ITEM_ID> \
     --actor worker:t3:<THREAD_ID> --session <THREAD_ID> \
     --lease 2h --request-id <TOKEN> --json
   ```
   Or claim the highest-priority unblocked item directly with `claim --next --project <PROJECT>`.
3. **Bind active workspace/branch/PRs.** Use stable `--binding-key` values (`workdirectory:<slug>`, `t3_thread:<id>`, `pr:<Repo>#<num>`):
   ```sh
   ../../../otter item bind <ITEM_ID> --kind workdirectory \
     --ref <SLUG> --binding-key workdirectory:<SLUG> \
     --actor worker:t3:<THREAD_ID> --json
   ```
4. **Post concise milestone updates.** `note` refreshes your claim heartbeat automatically; use `heartbeat` alone only on long silent runs:
   ```sh
   ../../../otter item note <ITEM_ID> --actor worker:t3:<THREAD_ID> \
     --summary "Root cause confirmed; adding regression test" \
     --request-id <TOKEN> --json
   ```
5. **File unrelated bugs/ideas without expanding scope.** Do not fix side issues in the current branch or set `priority`. File to `inbox` with `impact` and provenance:
   ```sh
   ../../../otter item add --title "<Short specific title>" \
     --kind bug --impact high --project <PROJECT> --area <AREA> \
     --discovered-during <CURRENT_ITEM_ID> \
     --description "<Observed fact + repro hint>" \
     --actor worker:t3:<THREAD_ID> --request-id <TOKEN> --json
   ```
   If exit `3` (`DUPLICATE_CANDIDATES`) fires, inspect returned matches: attach a `note` to the existing item instead of duplicating, or re-run with `--allow-duplicate` only when genuinely distinct.
6. **Report blockers explicitly.** Distinguish true blockers (`decision`, `external`, `dependency`) from normal waiting:
   ```sh
   ../../../otter item block <ITEM_ID> --actor worker:t3:<THREAD_ID> \
     --kind decision --reason "<Why stopped>" \
     --question "<Single concrete question for the user>" --json
   ```
7. **Complete with evidence.**
   - **PR-backed work:** Verify tests (and `ui-visual-evidence` captures for visible UI changes), open PR(s) if authorized, bind PR URL(s), then move to `review` — **do not** merge or mark `done` until the user explicitly requests `land-prs` and merge SHAs are confirmed:
     ```sh
     ../../../otter item review <ITEM_ID> --actor worker:t3:<THREAD_ID> \
       --evidence "<Command + pass count; artifact paths; PR URL>" --json
     ```
   - **Non-PR work** (spikes, audits, docs/ops checks with no repo diff): close directly to `done` only when every acceptance criterion has attached evidence:
     ```sh
     ../../../otter item close <ITEM_ID> --reason verified_non_pr \
       --evidence "<Command + result or artifact path>" \
       --actor worker:t3:<THREAD_ID> --json
     ```

## Coordinator Runbook

1. **Intake & dedupe:** Check `./otter item dedupe "<title>" --json` or let `add` catch matches (exit `3`). Register new projects with `./otter item project add <SLUG> --kind repo`.
2. **Triage `inbox -> ready`:** Only a developer or the coordinator sets `priority` (`p0..p3`) and promotes items. Confirm `kind`, `impact`, `projects`, `area:*` tag(s), and >= 1 verifiable `--accept` criterion:
   ```sh
   ./otter item triage <ITEM_ID> --priority p1 --owner coordinator \
     --area api --accept "<Verifiable check>" --actor coordinator --json
   ```
3. **Start a workdirectory (only on explicit request):** Follow [using-otterfactory](../using-otterfactory/SKILL.md) to run `./otter create SLUG REPO... --item <ITEM_ID>`, create/update the T3 project, and launch the thread. Bind the returned T3 thread link with `--kind t3_thread --binding-key t3_thread:<THREAD_ID>`.
4. **Cross-project reporting:** Run `./otter item report --since <ISO_UTC> --json` and present `rendered_text` (or a concise summary) covering active items & owners (flagging stale leases), changes since last report, **blocked** vs. **waiting**, next ready queue, and decisions that need user input.
5. **Adopt existing workdirectories safely:** Run `./otter item adopt --dry-run --json` before `./otter item adopt --json`. Adoption is idempotent and never edits `workdirectory.json` or `notes.md`.
6. **Post-merge & cleanup:** After `land-prs` verifies merge SHAs, bind each merge SHA and run `./otter item close <ITEM_ID> --reason verified_merged --evidence "<PR + merge SHA>" --meta '{"mergeSha":"<SHA>"}' --actor coordinator --json`. Leave the workdirectory open until the user asks for cleanup; items survive `archive`, `restore`, and `delete`.

## Exceptions & Safe Recovery

- **`ALREADY_CLAIMED` (exit `3`):** Another actor holds a lease. Do not overwrite or start editing. Pick another `ready` item, or report the conflict if the user assigned that exact ID.
- **`VERSION_CONFLICT` (exit `3`):** Re-read `show` / `context`, reconcile your edit, and retry with the new `--expect-version`.
- **`NESTED_WORKTREE_STORE_REFUSED` (exit `4`):** You invoked `./otter item` from a linked `OtterFactory` worktree. Re-run using the printed `canonical_cli` (or pass `--db <sandbox.db>` for a draft trial).
- **Stale lease with dirty checkout:** Inspect live `observed_workspace.repos.<Repo>.dirty` via `show` / `context` before `reclaim <ITEM_ID> --reason "<why>"`. Never reset or discard uncommitted changes; review `git status` and `git diff` first.
- **Interrupted workdirectory / T3 thread setup:** Run `./otter item doctor --json`. Compare `./otter status <SLUG>`, `t3_project_list`, and `t3_thread_list` (reusing the same `clientRequestId` on lost thread launches). Bind existing resources instead of recreating them.
- **Backup & export:** Run `./otter item backup --json` for a hot SQLite snapshot + deterministic JSONL export under `.workdirectories/.tracker/backups/`.
- **Lost context after compaction:** Always run `context <ITEM_ID>` before resuming edits.
