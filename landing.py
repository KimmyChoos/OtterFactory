"""Read-only, all-repository preflight for the land-prs skill."""

import json
import os
import re
import subprocess
from graphlib import CycleError, TopologicalSorter

from factory import fetch, git, local_setting, source


def github_env():
    """Select a stored github.com login, independent of the active account."""
    env = dict(os.environ, GH_HOST="github.com")
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_REPO"):
        env.pop(key, None)
    account = local_setting("otter.githubUser")
    if account is None:
        status = subprocess.check_output(
            ["gh", "auth", "status", "--hostname", "github.com", "--json", "hosts"],
            env=env, text=True,
        )
        accounts = json.loads(status)["hosts"].get("github.com", [])
        if not accounts:
            raise RuntimeError("No github.com login found. Run gh auth login --hostname github.com")
        if len(accounts) != 1:
            raise RuntimeError(
                "Multiple github.com logins. In OtterFactory run git config --local otter.githubUser LOGIN"
            )
        if accounts[0].get("state") != "success":
            raise RuntimeError("Check your github.com login with gh auth status")
        account = accounts[0]["login"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", account):
        raise ValueError("Invalid GitHub login. Check otter.githubUser")
    token = subprocess.check_output(
        ["gh", "auth", "token", "--hostname", "github.com", "--user", account],
        env=env, text=True,
    ).strip()
    if not token:
        raise RuntimeError("GitHub login unavailable")
    env = dict(env, GH_TOKEN=token)
    login = subprocess.check_output(["gh", "api", "user", "--jq", ".login"], env=env, text=True).strip()
    if login != account:
        raise RuntimeError("Unexpected GitHub account. Check otter.githubUser and gh credentials")
    return login, env


def github_repo(env, origin):
    """A transfer can leave the manifest and both Git URLs pointing at a redirect."""
    return subprocess.check_output(
        ["gh", "api", f"repos/{origin}", "--jq", ".full_name"], env=env, text=True
    ).strip()


def verify_task(task):
    task.require("active")
    task.validate()
    for name, entry in task.repos.items():
        if entry["origin"].startswith("/"):
            raise ValueError(f"{name}: landing needs a GitHub origin")
    login, env = github_env()
    for name, entry in task.repos.items():
        if github_repo(env, entry["origin"]) != entry["origin"]:
            raise ValueError(f"{name}: GitHub repository differs from the saved origin")
    return login, env


def ancestor(repo, older, newer):
    result = subprocess.run(
        ["git", "-C", repo, "merge-base", "--is-ancestor", older, newer], check=False
    )
    if result.returncode > 1:
        raise RuntimeError(f"Could not compare {older} and {newer}")
    return result.returncode == 0


def branches(repo, primary):
    """Include locally unpushed and remote-only layers of this task."""
    local, remote = {}, {}
    refs = git(repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads")
    for line in refs.splitlines():
        sha, ref = line.split()
        local[ref.removeprefix("refs/heads/")] = sha
    refs = git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{primary}*")
    for line in refs.splitlines():
        sha, ref = line.split()
        remote[ref.removeprefix("refs/heads/")] = sha
    for branch in sorted(local.keys() | remote.keys()):
        if branch == primary or branch.startswith(primary + "--"):
            yield branch, local.get(branch), remote.get(branch)


def pull_requests(env, origin, branch):
    fields = (
        "number,url,state,headRefOid,headRefName,baseRefOid,baseRefName,"
        "mergeable,mergeStateStatus,isDraft,isCrossRepository,statusCheckRollup,"
        "reviewDecision,autoMergeRequest"
    )
    data = subprocess.check_output(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            origin,
            "--head",
            branch,
            "--state",
            "all",
            "--json",
            fields,
        ],
        env=env,
        text=True,
    )
    return [
        pr for pr in json.loads(data) if not pr["isCrossRepository"] and pr["headRefName"] == branch
    ]


def issues(pr):
    if pr["isDraft"]:
        yield "draft"
    if pr["autoMergeRequest"]:
        yield "auto-merge enabled outside the coordinated sequence"
    if pr["mergeable"] != "MERGEABLE" or pr["mergeStateStatus"] != "CLEAN":
        yield f"{pr['mergeable']}/{pr['mergeStateStatus']}"
    if pr["reviewDecision"] in ("CHANGES_REQUESTED", "REVIEW_REQUIRED"):
        yield pr["reviewDecision"]
    for check in pr["statusCheckRollup"] or []:
        state = check.get("state") or check.get("conclusion") or check.get("status")
        if state not in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            yield f"{check.get('name') or check.get('context')}: {state}"


def preflight(task):
    login, env = verify_task(task)
    blocked, opened, done, dependencies = [], {}, set(), {}
    for name, entry in task.repos.items():
        repo, tree, origin = source(name), task.path / name, entry["origin"]
        if git(tree, "status", "--porcelain", binary=True):
            blocked.append(f"{name}: uncommitted changes")
        main = fetch(repo, "main")
        for branch, local, remote in branches(repo, task.branch):
            key = name + branch[len(task.branch) :].replace("--", ":", 1)
            prs = pull_requests(env, origin, branch)
            candidates = [pr for pr in prs if pr["state"] == "OPEN"]
            if len(candidates) > 1:
                blocked.append(f"{key}: multiple open PRs, resolve ambiguity")
                continue
            if not candidates:
                merged = any(
                    pr["state"] == "MERGED"
                    and pr["baseRefName"] == "main"
                    and pr["headRefOid"] == (local or remote)
                    for pr in prs
                )
                if (
                    merged
                    and (not local or not remote or local == remote)
                    or (not local or ancestor(repo, local, main))
                    and (not remote or ancestor(repo, fetch(repo, branch), main))
                ):
                    done.add(key)
                else:
                    blocked.append(f"{key}: no open PR for outstanding work")
                continue

            pr = candidates[0]
            head, base = pr["headRefOid"], pr["baseRefName"]
            opened[key] = {
                "url": pr["url"],
                "head": head,
                "base": base,
                "baseSha": pr["baseRefOid"],
                "branch": branch,
            }
            dependencies[key] = set()
            if remote != head or (local and local != head) or fetch(repo, branch) != head:
                blocked.append(f"{key}: local, remote or PR head changed")
                continue
            if base == "main":
                base_sha = main
            elif base == task.branch or base.startswith(task.branch + "--"):
                parent = name + base[len(task.branch) :].replace("--", ":", 1)
                dependencies[key].add(parent)
                base_sha = fetch(repo, base)
            else:
                blocked.append(f"{key}: unexpected base {base}")
                continue
            if pr["baseRefOid"] != base_sha or not ancestor(repo, base_sha, head):
                blocked.append(f"{key}: behind {base} or base changed")
            if not ancestor(repo, main, head):
                blocked.append(f"{key}: missing latest origin/main")
            blocked.extend(f"{key}: {reason}" for reason in issues(pr))

    for key, parents in dependencies.items():
        for parent in parents - opened.keys():
            blocked.append(f"{key}: retarget from {parent} to main and refresh")
    for child, parents in task.depends_on.items():
        if child in done:
            continue
        if child not in opened or not isinstance(parents, list):
            blocked.append(f"{child}: invalid dependency entry")
            continue
        for parent in parents:
            if parent not in opened and parent not in done:
                blocked.append(f"{child}: missing dependency {parent}")
            elif parent in opened:
                dependencies[child].add(parent)
    try:
        order = [key for key in TopologicalSorter(dependencies).static_order() if key in opened]
    except CycleError:
        blocked.append("Circular PR dependencies")
        order = []
    return {
        "login": login,
        "ready": not blocked,
        "blockers": blocked,
        "prs": opened,
        "mergedOrUnchanged": sorted(done),
        "order": order,
        "next": order[0] if order and not blocked else None,
    }
