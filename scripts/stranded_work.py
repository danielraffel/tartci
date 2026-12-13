#!/usr/bin/env python3
"""Report committed work left in configured agent checkouts."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.9 hosts use the pinned interpreter
    tomllib = None  # type: ignore[assignment]

STRANDED = ("unpushed-commits", "pushed-no-PR", "finished-lane-no-PR", "dirty-idle",
            "pr-unknown", "unknown")
Runner = Callable[..., subprocess.CompletedProcess]


def _run(args: Sequence[str], cwd: pathlib.Path, runner: Runner = subprocess.run) -> str:
    try:
        result = runner(args, cwd=str(cwd), text=True, capture_output=True,
                        timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _git(args: Sequence[str], cwd: pathlib.Path, runner: Runner) -> str:
    return _run(["git", "--no-optional-locks", "-C", str(cwd), *args], cwd, runner)


def _repo_slug(path: pathlib.Path, runner: Runner) -> Optional[str]:
    raw = _git(["config", "--get", "remote.origin.url"], path, runner)
    if not raw:
        return None
    raw = raw.removesuffix(".git")
    if "://" in raw:
        parts = raw.rstrip("/").split("/")
        raw = "/".join(parts[-2:])
    elif ":" in raw:
        raw = raw.rsplit(":", 1)[-1]
    return raw if "/" in raw else None


def _worktrees(primary: pathlib.Path, runner: Runner) -> Optional[List[pathlib.Path]]:
    """Worktree paths of a primary repository, or None when git cannot list them.

    A successful listing always names the primary itself, so empty output is a failure.
    """
    output = _git(["worktree", "list", "--porcelain"], primary, runner)
    if not output:
        return None
    paths = []
    for line in output.splitlines():
        if line.startswith("worktree "):
            path = pathlib.Path(line[9:]).expanduser()
            if path.is_dir() and path not in paths:
                paths.append(path)
    return paths


def configured_roots(profile: Optional[pathlib.Path] = None) -> Dict[str, List[pathlib.Path]]:
    data: Dict[str, Any] = {}
    profile = profile or pathlib.Path(os.environ.get(
        "TARTCI_FLEET_PROFILE", pathlib.Path.home() / ".config/tartci/macos-fleet-profile.toml"))
    if tomllib is not None and profile.is_file():
        try:
            with profile.open("rb") as handle:
                data = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
    section = data.get("stranded_work") or {}
    if section.get("enabled", True) is False:
        return {"roots": [], "lanes_roots": [], "primary_repos": []}
    reclaim = data.get("reclaim") or {}
    if not section:
        worktrees = reclaim.get("worktrees_root")
        repo = reclaim.get("repo")
        if worktrees:
            section = {"roots": [worktrees], "lanes_roots": [worktrees + "/lanes"]}
        if repo:
            section.setdefault("primary_repos", []).append(repo)
    values = section.get("roots") or os.environ.get("TARTCI_STRANDED_WORK_ROOTS", "").split(os.pathsep)
    lanes = section.get("lanes_roots") or os.environ.get("TARTCI_STRANDED_LANES_ROOTS", "").split(os.pathsep)
    primaries = section.get("primary_repos") or os.environ.get("TARTCI_STRANDED_PRIMARY_REPOS", "").split(os.pathsep)
    return {
        "roots": [pathlib.Path(value).expanduser() for value in values if value],
        "lanes_roots": [pathlib.Path(value).expanduser() for value in lanes if value],
        "primary_repos": [pathlib.Path(value).expanduser() for value in primaries if value],
    }


def _remote_branch(path: pathlib.Path, branch: str, runner: Runner) -> Tuple[bool, Optional[str]]:
    upstream = _git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"], path, runner)
    remote = upstream if upstream and "/" in upstream else None
    if remote:
        return True, remote
    exists = bool(_git(["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"], path, runner))
    return exists, f"origin/{branch}" if exists else None


def _count_from(path: pathlib.Path, base: str, runner: Runner) -> Optional[int]:
    """Commits in HEAD beyond `base`; None when git cannot say."""
    if not base:
        return None
    value = _git(["rev-list", "--count", f"{base}..HEAD"], path, runner)
    try:
        return int(value)
    except ValueError:
        return None


def _unpushed(path: pathlib.Path, runner: Runner) -> Optional[int]:
    """Commits reachable from HEAD that no remote-tracking ref contains; None when git fails."""
    value = _git(["rev-list", "--count", "HEAD", "--not", "--remotes"], path, runner)
    try:
        return int(value)
    except ValueError:
        return None


def _detached_branches(path: pathlib.Path, runner: Runner) -> List[str]:
    """Names of origin branches (other than main) whose history contains a detached HEAD."""
    output = _git(["branch", "-r", "--contains", "HEAD", "--format=%(refname:short)"], path, runner)
    names = []
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("origin/") and line not in ("origin/HEAD", "origin/main"):
            names.append(line[len("origin/"):])
    return names


def _failed_row(path: pathlib.Path, reason: str) -> Dict[str, Any]:
    return {"path": str(path), "branch": reason, "ahead": 0, "unpushed_commits": 0,
            "last_commit": None, "dirty": False, "remote_branch": None, "remote_ref": None,
            "open_pr": None, "classification": "unknown"}


def _ahead(path: pathlib.Path, runner: Runner) -> Tuple[Optional[int], Optional[int]]:
    """(commits beyond upstream or origin/main, commits beyond origin/main); None when unreadable."""
    upstream = _git(["rev-parse", "--verify", "@{upstream}"], path, runner)
    main = _git(["rev-parse", "--verify", "origin/main"], path, runner)
    return _count_from(path, upstream or main, runner), _count_from(path, main, runner)


def _last_commit(path: pathlib.Path, runner: Runner) -> Optional[str]:
    return _git(["show", "-s", "--format=%cI", "HEAD"], path, runner) or None


def _lane_finished(path: pathlib.Path) -> bool:
    marker = path / "exit"
    try:
        return marker.read_text(encoding="utf-8").strip() == "0"
    except OSError:
        return False


def _pr_client(slug: str, override: Optional[Sequence[str]]) -> Optional[Sequence[str]]:
    """The read client for a repository: Generous-Corp reads use ghread, the rest ghapp."""
    if override:
        return override
    return ["ghread", "api"] if slug.startswith("Generous-Corp/") else ["ghapp", "api"]


def _pr_map(slug: str, client: Optional[Sequence[str]], runner: Runner) -> Optional[Set[str]]:
    """Head branches of open same-repository PRs, or None when the read fails."""
    if not client:
        return None
    branches: Set[str] = set()
    for page in range(1, 11):
        command = list(client) + [f"repos/{slug}/pulls?state=open&per_page=100&page={page}"]
        try:
            result = runner(command, text=True, capture_output=True, timeout=20, check=False)
            if result.returncode != 0:
                return None
            rows = json.loads(result.stdout or "[]")
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            return None
        if not isinstance(rows, list):
            return None
        for row in rows:
            head = row.get("head") if isinstance(row, dict) else None
            repo = head.get("repo") if isinstance(head, dict) else None
            if (isinstance(head, dict) and isinstance(head.get("ref"), str)
                    and isinstance(repo, dict) and repo.get("full_name") == slug):
                branches.add(head["ref"])
        if len(rows) < 100:
            return branches
    return None


def scan(config: Dict[str, List[pathlib.Path]], *, now: Optional[float] = None,
         pr_client: Optional[Sequence[str]] = None, runner: Runner = subprocess.run) -> Dict[str, Any]:
    now = time.time() if now is None else now
    allowed = [path.resolve() for path in config.get("roots", []) if path.is_dir()]
    candidates: List[pathlib.Path] = []
    rows: List[Dict[str, Any]] = []
    for primary in config.get("primary_repos", []):
        # A configured repository that cannot be enumerated is reported, never dropped.
        listed = _worktrees(primary, runner) if primary.is_dir() else None
        if listed is None:
            rows.append(_failed_row(primary, "(worktree-list-unavailable)"))
        else:
            candidates.extend(listed)
    for lanes in config.get("lanes_roots", []):
        if not lanes.is_dir() or not any(lanes.resolve() == root or root in lanes.resolve().parents for root in allowed):
            continue
        candidates.extend(child for child in lanes.iterdir() if child.is_dir() and (child / ".git").exists())
    pr_cache: Dict[str, Optional[Set[str]]] = {}
    for path in sorted(set(candidates)):
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not any(resolved == root or root in resolved.parents for root in allowed):
            continue
        branch = _git(["symbolic-ref", "--short", "HEAD"], path, runner) or "(detached)"
        detached = branch == "(detached)"
        ahead, main_ahead = _ahead(path, runner)
        unpushed = _unpushed(path, runner)
        readable = bool(_git(["rev-parse", "--verify", "--quiet", "origin/main"], path, runner))
        detached_names = _detached_branches(path, runner) if detached else []
        if detached:
            remote_ref = f"origin/{detached_names[0]}" if detached_names else None
            remote = bool(detached_names)
        else:
            remote, remote_ref = _remote_branch(path, branch, runner)
        dirty = bool(_git(["status", "--porcelain", "--untracked-files=all"], path, runner))
        last = _last_commit(path, runner)
        slug = _repo_slug(path, runner)
        prs = None
        if slug:
            if slug not in pr_cache:
                pr_cache[slug] = _pr_map(slug, _pr_client(slug, pr_client), runner)
            prs = pr_cache[slug]
        if prs is None:
            pr_open = None
        elif detached:
            pr_open = any(name in prs for name in detached_names)
        else:
            pr_open = branch in prs
        finished = _lane_finished(path)
        idle = False
        if last:
            try:
                stamp = datetime.datetime.fromisoformat(last.strip().replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.astimezone()
                idle = now - stamp.timestamp() > 24 * 3600
            except ValueError:
                pass
        if not readable or unpushed is None or ahead is None or main_ahead is None:
            classification = "unknown"
        elif main_ahead and not remote and not unpushed:
            # Held only by a non-origin remote (a fork) or another origin branch:
            # there is no origin branch to look a PR up by.
            classification = "unknown"
        elif unpushed:
            classification = "unpushed-commits"
        elif main_ahead and remote and pr_open is None:
            classification = "pr-unknown"
        elif main_ahead and remote and pr_open is False:
            classification = "finished-lane-no-PR" if finished else "pushed-no-PR"
        elif dirty and idle:
            classification = "dirty-idle"
        else:
            classification = "ok"
        rows.append({"path": str(resolved), "branch": branch, "ahead": ahead or 0,
                     "unpushed_commits": unpushed or 0,
                     "last_commit": last, "dirty": dirty, "remote_branch": remote,
                     "remote_ref": remote_ref, "open_pr": pr_open,
                     "classification": classification})
    counts = {name: sum(row["classification"] == name for row in rows)
              for name in ("unpushed-commits", "pushed-no-PR", "finished-lane-no-PR", "dirty-idle",
                           "pr-unknown", "unknown", "ok")}
    return {"schema": 1, "checked_at": time.time(), "roots": [str(root) for root in allowed],
            "configured": bool(allowed), "worktrees": rows, "counts": counts}


def summary(value: Dict[str, Any]) -> str:
    if not value.get("configured", True):
        return "stranded work: unconfigured (no roots)"
    counts = value.get("counts") or {}
    stranded = sum(counts.get(name, 0) for name in STRANDED)
    return f"stranded work: {stranded} ({counts.get('unpushed-commits', 0)} unpushed, {counts.get('pushed-no-PR', 0) + counts.get('finished-lane-no-PR', 0)} no PR)"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="tartci stranded-work")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--profile", type=pathlib.Path)
    parser.add_argument("--state-dir", type=pathlib.Path, default=pathlib.Path(os.environ.get(
        "TARTCI_HOME", pathlib.Path.home() / ".tartci")) / "state")
    args = parser.parse_args(argv)
    config = configured_roots(args.profile)
    client = os.environ.get("TARTCI_GH_READ_CLIENT", "").split() or None
    value = scan(config, pr_client=client)
    destination = args.state_dir / "stranded-work.json"
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, destination)
    except OSError as exc:
        print(f"stranded-work: cannot write {destination}: {exc}", file=sys.stderr)
    print(json.dumps(value, sort_keys=True) if args.json else summary(value))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
