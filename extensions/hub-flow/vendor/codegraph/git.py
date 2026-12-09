"""git plumbing: HEAD, churn (git log --numstat), owners (CODEOWNERS / authors / blame), and diffs for updates."""
from __future__ import annotations

import fnmatch
import re
import subprocess
from collections import Counter, defaultdict


def _git(repo: str, *args, check=True) -> str:
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, errors="replace")
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def is_repo(repo: str) -> bool:
    return subprocess.run(["git", "-C", repo, "rev-parse", "--git-dir"], capture_output=True).returncode == 0


def head(repo: str) -> str | None:
    return _git(repo, "rev-parse", "HEAD", check=False).strip() or None


def ls_files(repo: str) -> list[str]:
    out = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    return [p for p in out.split("\0") if p]


def _parse_log(out: str) -> dict[str, dict]:
    res: dict[str, dict] = defaultdict(lambda: {"commits": 0, "authors": Counter()})
    author = None
    for line in out.splitlines():
        if line.startswith("@@"):
            author = line[2:]
        elif line.strip():
            r = res[line.strip()]
            r["commits"] += 1
            r["authors"][author] += 1
    return res


def churn(repo: str, since: str) -> dict[str, dict]:
    """path -> {commits, authors{name: commits}} over `git log --since` (name-only: --numstat line counts cost
    ~40x more on large histories, 59 s vs 1.5 s on VS Code)."""
    return _parse_log(_git(repo, "log", f"--since={since}", "--no-merges", "--no-renames", "--name-only",
                           "--format=@@%an", check=False))


class CodeOwners:
    def __init__(self, repo: str, paths: set[str]):
        self.rules: list[tuple[re.Pattern, list[str]]] = []
        for c in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS", ".gitlab/CODEOWNERS"):
            if c in paths:
                for line in open(f"{repo}/{c}", encoding="utf-8", errors="replace"):
                    line = line.split("#", 1)[0].strip()
                    if not line or line.startswith("["):
                        continue
                    pat, *owners = line.split()
                    if owners:
                        self.rules.append((self._rx(pat), owners))
                self.source = c
                break
        else:
            self.source = None

    @staticmethod
    def _rx(pat: str) -> re.Pattern:
        anchored = pat.startswith("/") or "/" in pat.rstrip("/")
        p = pat.strip("/")
        body = fnmatch.translate(p).replace(r"\Z", "").replace("(?s:", "(?:")
        body = body.replace(".*.*", ".*")
        pre = "^" if anchored else r"(?:^|.*/)"
        return re.compile(pre + body + r"(?:/.*)?$")

    def owners(self, path: str) -> list[str]:
        hit = []
        for rx, owners in self.rules:
            if rx.match(path):
                hit = owners
        return hit


def changed(repo: str, base: str) -> dict[str, str]:
    """path -> A|M|D since `base` (committed) plus uncommitted worktree changes. Renames become D + A."""
    out: dict[str, str] = {}
    for line in _git(repo, "diff", "--name-status", "-M", base, "HEAD").splitlines():
        parts = line.split("\t")
        st = parts[0][:1]
        if st == "R":
            out[parts[1]] = "D"
            out[parts[2]] = "A"
        elif st in "AMDTC":
            out[parts[-1]] = {"T": "M", "C": "A"}.get(st, st)
    for line in _git(repo, "status", "--porcelain", "-z", "--untracked-files=all").split("\0"):
        if len(line) < 4:
            continue
        x, path = line[:2], line[3:]
        out[path] = "D" if "D" in x else ("A" if "?" in x or "A" in x else "M")
    return out


def blame_owners(repo: str, path: str) -> Counter:
    out = _git(repo, "blame", "--line-porcelain", "-w", "HEAD", "--", path, check=False)
    return Counter(line[7:] for line in out.splitlines() if line.startswith("author "))


def churn_range(repo: str, rev_range: str) -> dict[str, dict]:
    """Like churn() but for an explicit commit range (used by update)."""
    return _parse_log(_git(repo, "log", rev_range, "--no-merges", "--no-renames", "--name-only", "--format=@@%an",
                           check=False))
