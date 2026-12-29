# OtterFactory

A workdirectory gives a T3 task its own thread, a Git worktree per repo, and one
place for notes and artifacts. A coordinating thread can start another task while
the first one runs. The agent can later land a set of related pull requests together.

## In T3

Ask the agent to **start a workdirectory for onboarding in Server and Client**.
The [workspace skill](.agents/skills/using-otterfactory/SKILL.md) creates the
checkouts, registers their parent as a T3 project, and opens the task in a new
thread. The original thread stays available. No particular planning process is required.

The coordinator saves the worker's opening message in `brief.md` at the
workdirectory root and links it alongside the thread. Your original wording
appears first. Prior decisions, the coordinator's interpretation, assumptions,
repo choices, expected results and operating instructions follow separately.
Each checkout has a reason, and read-only references are listed separately.
The coordinator marks any missing text or redactions and omits credentials.

Ask to **land this workdirectory** to prepare, publish and merge its PRs. The
[landing skill](.agents/skills/land-prs/SKILL.md) checks all repos first and
rechecks the remaining PRs after each merge. The task stays open for follow-up.

Ask to **clean up this workdirectory** to [archive the task and its T3 project,
then settle its thread](.agents/skills/workdirectory-cleanup/SKILL.md).
Ask to **archive** it alone to leave the thread's status unchanged. Deletion
requires a separate request.

For visible UI changes, task instructions point workers to the
[visual evidence skill](.agents/skills/ui-visual-evidence/SKILL.md). It walks through
the real interface on phone and desktop with mock data only. Captures stay in the
task's local `artifacts/ui/` folder.

For iOS apps, task instructions point workers to the
[TestFlight skill](.agents/skills/ios-testflight/SKILL.md) for unsigned Release
archives and unattended App Store Connect API key uploads.

These skills live in this checkout. To use them from a parent workspace, reference
their paths in that workspace's AGENTS.md. No global skill installation is required.

### Try a skill before it merges

Ask the feature worker to start a separate OtterFactory workdirectory and worker
for the improvement. Then ask it to [try the draft](.agents/skills/using-otterfactory/SKILL.md#try-a-draft-skill-on-a-feature)
on the original feature only. Evidence stays local and shared defaults stay unchanged.
You can request landing for either task by name or name both together.

## Local commands

Put OtterFactory beside the primary checkouts. Use Python 3.9+, Git, tar and
GitHub CLI on macOS or Linux. The agent handles T3 and remote mutations.
The CLI prints JSON and works without a running service.

```sh
./otter create onboarding Server Client
./otter add onboarding Docs
./otter list
./otter status onboarding
./otter identity onboarding
./otter preflight onboarding
```

### GitHub setup

Each developer uses their own clone and GitHub login. With one stored
`github.com` login in `gh` and standard GitHub SSH or HTTPS remotes, no Factory
settings are needed. Configure your Git author name, email and push credentials
for the same developer. Repository owners come from the remotes, so an
organization name never needs to match your login.

Run either of these commands **in the main OtterFactory clone** as needed.
Replace the example login and alias with your own.

```sh
git config --local otter.githubUser alice
git config --local otter.sshHost gh-alice
```

- Set `otter.githubUser` when more than one login is stored or when you want
  to pin one account. Otherwise Factory discovers the sole login with
  `gh auth status --hostname github.com --json hosts`. Factory ignores inherited
  tokens for its GitHub CLI calls and checks the selected token against
  `gh api user`. It leaves the active account unchanged.
- Set `otter.sshHost` to require your existing trusted SSH alias on all managed
  GitHub remotes, such as `git@gh-alice:example-org/Client.git`. This disables
  direct github.com SSH and HTTPS for this Factory clone. Without a pin, use
  `git@github.com:example-org/Client.git`, `ssh://git@github.com/example-org/Client.git`
  or `https://github.com/example-org/Client.git`. The `.git` suffix is optional.

Use `./otter identity NAME` before publishing. It checks the CLI login and
requires one fetch URL and one push URL per checkout that resolve to exactly
the saved `OWNER/REPO`, including case. It also checks the repository name
returned by GitHub to catch stale redirects. Check Git author and transport credentials
separately as described in the [landing skill](.agents/skills/land-prs/SKILL.md).
Local absolute paths still work for offline tasks without GitHub landing.

After a repository transfer, reconcile the verified new owner in the primary
remote and each affected local `workdirectory.json` (including archived tasks)
before landing or cleanup. Factory never follows an owner change automatically.

## Task tracker

`./otter item ...` manages canonical cross-project items (bugs, features,
improvements, chores, spikes) in a local SQLite WAL store under
`.workdirectories/.tracker/tracker.db`, with FTS5 deduplication, strict `inbox`
triage, orthogonal `impact` vs. `priority`, DAG dependencies, atomic lease claims,
idempotent `--request-id` retries, and cross-project coordinator reports. See the
[task-tracker skill](.agents/skills/task-tracker/SKILL.md) for the operating runbook.

The tracker engine (`tracker/`) has zero OtterFactory imports and can also run
standalone: `python3 -m tracker --db /path/to/sandbox.db ready`. `factory_tracker.py`
binds it to OtterFactory workdirectories (`./otter create ... --item <id>`,
`./otter item adopt --dry-run`), hydrates live Git/workdirectory status without
duplicating it, refuses accidental stores inside linked `OtterFactory` worktrees,
and preserves items and evidence across `archive`, `restore`, and `delete`.

Each clone has its own tracker. New stores discover sibling repos and the
workspace. Register other projects with `./otter item project add NAME --kind infra`.
Existing projects and history stay intact. Reports expose pending decisions in
`decisions`. The `--verified-by` option records attribution. PR-backed work
still goes through review, and workers closing merged work must supply a merge SHA.

Each new checkout starts at the SHA freshly fetched from its own `origin/main`.
An unavailable main aborts creation. Local main and its uncommitted changes stay put.
Running `./otter create` directly creates a [brief template](.agents/skills/using-otterfactory/SKILL.md#launch-brief)
with checkout paths and any `--item` ID. The coordinator completes it before
launching T3. Later changes go in `notes.md` so the original handoff stays intact.

```text
.workdirectories/onboarding/
  workdirectory.json
  AGENTS.md
  brief.md
  notes.md
  artifacts/
  Server/
  Client/
  Docs/
```

The whole folder is ignored by Git. Keep workspace files local. Commits in the
linked checkouts belong to their respective repos.

## Landing order

The default head in each repo is `otter/onboarding`. Name extra layers
`otter/onboarding--schema`, for example, and target the preceding branch.
Preflight infers that stack from the PR bases. Express cross-repo dependencies
in the manifest's `dependsOn` field. To wait for Server's schema layer before Client,
use `"dependsOn": {"Client": ["Server:schema"]}`.

Preflight reports blockers, the merge order and the next eligible PR. It exits
nonzero if the set is blocked. It checks local and remote heads, GitHub mergeability,
checks and ancestry against both the PR base and current main. Merges across repos
are sequential. A later failure can leave earlier PRs merged.

For GitHub enforcement, configure a strict required check on main with no bypass.
Use a check that runs on every PR to main, such as this repo's **OtterFactory tests**.
For repos without a suitable check, [current-main.yml](github/current-main.yml) can
be placed under `.github/workflows/` and paired with [this ruleset](github/strict-main.json).
Install the workflow before requiring the check. A local preflight alone cannot
block GitHub's merge button or close the race with a concurrent update to main.

## Archive and restore

Stop writers before running `./otter archive onboarding`. It keeps notes, artifacts,
branches and metadata in place, and removes the checkouts. Dirty checkouts get
a compressed local filesystem snapshot and a binary patch for the staged changes.
This includes untracked and ignored files, which can be sensitive or large.
The snapshots are local and unencrypted. Leave the saved branches at their archived tips.

`./otter restore onboarding` rebuilds the worktrees at the saved commits, preserving
the distinction between staged and unstaged changes. It removes snapshots after success.

`./otter delete onboarding` permanently removes the local task, including dirty
work, archived data and primary task branches. Extra stack branches, remote branches,
PRs and T3 history remain.

## Tests

Run `python3 -m unittest discover -s tests -v`. The tests create temporary Git
origins and checkouts. No GitHub account or network is needed.
