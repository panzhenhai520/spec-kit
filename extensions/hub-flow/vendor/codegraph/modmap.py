"""Files -> modules, and the Level-1 module graph.

Module keys are logical directory paths: JVM source roots (src/main/java, src/test/scala, ...) are dropped and the
package prefix shared by a whole build module (org/apache/kafka) is collapsed, so main and test code of one package
land in one module. The partition is chosen by budgeted splitting: start from the repository root and repeatedly
split the largest module (by LOC) into its sub-directories while the module count stays <= max_modules. A fixed
--depth truncates keys instead. The partition is stored, so `update` keeps module identities stable.
"""
from __future__ import annotations

import heapq
import posixpath as pp
import re
from collections import Counter, defaultdict

JVM_ROOT = re.compile(r"^(.*?)/?src/[A-Za-z]+/(?:java|scala|kotlin|groovy)(?:/|$)(.*)$")


def logical_dirs(paths: list[str]) -> dict[str, str]:
    """path -> logical directory."""
    raw = {}
    jvm: dict[str, list[str]] = defaultdict(list)
    for p in paths:
        d = pp.dirname(p)
        m = JVM_ROOT.match(d + "/" if d else "")
        if m:
            bm, pkg = m.group(1), m.group(2).strip("/")
            raw[p] = (bm, pkg)
            jvm[bm].append(pkg)
        else:
            raw[p] = (None, d)
    prefix = {}
    for bm, pkgs in jvm.items():
        segs = [x.split("/") for x in pkgs if x]
        common = []
        if segs:
            for parts in zip(*segs):
                if len(set(parts)) != 1:
                    break
                common.append(parts[0])
        # keep the shortest package as a module of its own: never strip the full path of every file
        shortest = min((len(s) for s in segs), default=0)
        prefix[bm] = common[: max(0, min(len(common), shortest - 1 if shortest == len(common) else len(common)))]
    out = {}
    for p, (bm, d) in raw.items():
        if bm is None:
            out[p] = d
        else:
            segs = d.split("/") if d else []
            k = len(prefix[bm])
            rest = segs[k:] if segs[:k] == prefix[bm] else segs
            out[p] = "/".join(x for x in [bm, *rest] if x)
    return out


def partition(ldirs: dict[str, str], loc: dict[str, int], max_modules: int = 300, depth: int | None = None) -> list[str]:
    """Module keys ("" is the repository root)."""
    if depth is not None:
        return sorted({"/".join(d.split("/")[:depth]) if d else "" for d in ldirs.values()})
    size: Counter = Counter()
    children: dict[str, set] = defaultdict(set)
    direct: Counter = Counter()
    for p, d in ldirs.items():
        segs = d.split("/") if d else []
        direct[d] += 1
        for i in range(len(segs) + 1):
            k = "/".join(segs[:i])
            size[k] += loc.get(p, 1)
            if i < len(segs):
                children[k].add("/".join(segs[: i + 1]))
    modules = {""}
    heap = [(-size[""], "")]
    while heap:
        _, k = heapq.heappop(heap)
        kids = children.get(k)
        if not kids:
            continue
        # a lone child chain (a/b/c with nothing else) is followed without spending budget
        add = len(kids) - (0 if direct.get(k) else 1)
        if len(modules) + add > max_modules:
            continue
        if not direct.get(k):
            modules.discard(k)
        for c in kids:
            modules.add(c)
            heapq.heappush(heap, (-size[c], c))
    return sorted(modules)


UNIT_MARKERS = {"package.json", "go.mod", "pom.xml", "build.gradle", "build.gradle.kts", "Cargo.toml", "setup.py",
                "pyproject.toml", "BUILD.bazel"}
MAX_MODULE_FILES = 300
MAX_MODULE_LOC = 100_000


def build_units(all_paths, ldirs: dict[str, str], gradle_includes: list[str] | None = None) -> dict[str, str]:
    """Logical keys of real build/package units -> what marks them: manifests (package.json incl. workspace members,
    go.mod, pom.xml, build.gradle, Cargo.toml, setup.py/pyproject.toml, *.csproj), Gradle `include`s, JVM build
    modules (the directory above src/<set>/<lang>), and top-level Python packages (an __init__.py directory whose
    parent is not a package)."""
    paths = set(all_paths)
    units: dict[str, str] = {"": "repository root"}
    inits = {pp.dirname(p) for p in paths if pp.basename(p) == "__init__.py"}
    for p in paths:
        b, d = pp.basename(p), pp.dirname(p)
        if JVM_ROOT.match(d + "/" if d else ""):
            continue                    # a manifest inside a JVM source root is a resource, not a unit
        if b in UNIT_MARKERS or b.endswith(".csproj"):
            units.setdefault(d, b)
        elif b == "__init__.py" and d and pp.dirname(d) not in inits:
            units.setdefault(d, "python package")
    for g in gradle_includes or []:
        units.setdefault(g, "gradle include")
    for p in ldirs:
        m = JVM_ROOT.match(pp.dirname(p) + "/")
        if m:
            units.setdefault(m.group(1).strip("/"), "jvm build module")
    # only units that hold source files
    have = set()
    for d in set(ldirs.values()):
        segs = d.split("/") if d else []
        for i in range(len(segs) + 1):
            have.add("/".join(segs[:i]))
    return {k: v for k, v in units.items() if k in have}


def partition_units(ldirs: dict[str, str], loc: dict[str, int], units: dict[str, str],
                    max_files: int = MAX_MODULE_FILES, max_loc: int = MAX_MODULE_LOC) -> list[str]:
    """Start from the build/package units, then split any module over the file or LOC budget into its
    sub-directories (the module keeps its direct files), repeatedly. The module count follows repository size;
    a directory with more direct files than the budget cannot be split further and stays one module."""
    modules = set(units)
    while True:
        files_of: dict[str, list[str]] = defaultdict(list)
        for p, d in ldirs.items():
            files_of[module_of(d, modules)].append(p)
        added = False
        for m, fs in files_of.items():
            if len(fs) <= max_files and sum(loc.get(p, 0) for p in fs) <= max_loc:
                continue
            k = len(m.split("/")) if m else 0
            kids = set()
            for p in fs:
                segs = ldirs[p].split("/") if ldirs[p] else []
                if len(segs) > k:
                    kids.add("/".join(segs[: k + 1]))
            new = kids - modules
            if new:
                modules |= new
                added = True
        if not added:
            break
    used = {module_of(d, modules) for d in ldirs.values()}
    return sorted(used)


def module_of(ldir: str, modules: set[str]) -> str:
    segs = ldir.split("/") if ldir else []
    for i in range(len(segs), -1, -1):
        k = "/".join(segs[:i])
        if k in modules:
            return k
    return ""


def name(key: str) -> str:
    return key or "(root)"


def build_modules(files: dict[str, dict], edges: list[dict], probs: list[dict], file_mod: dict[str, str],
                  churn: dict[str, dict], owners_of) -> tuple[dict[str, dict], dict[tuple, dict]]:
    """Level-1: module -> {files, loc, test_loc, langs, exports, fan_in, fan_out, churn, owners, ...};
    (src_module, dst_module) -> {weight, test_only, samples}."""
    dir_mod = {}
    for p, m in file_mod.items():
        dir_mod.setdefault(pp.dirname(p), m)

    def mod_of_target(t):
        return dir_mod.get(t[4:]) if t.startswith("dir:") else file_mod.get(t)

    mods: dict[str, dict] = {}
    for p, f in files.items():
        m = file_mod[p]
        r = mods.setdefault(m, {"key": m, "files": 0, "test_files": 0, "loc": 0, "test_loc": 0, "langs": Counter(),
                                "exports": [], "n_exports": 0, "churn_commits": 0,
                                "authors": Counter(), "owners": Counter(), "parse_errors": 0})
        r["files"] += 1
        r["loc"] += f.get("loc", 0)
        r["langs"][f.get("lang")] += f.get("loc", 0)
        if f.get("test"):
            r["test_files"] += 1
            r["test_loc"] += f.get("loc", 0)
        else:
            ex = [d["n"] for d in f.get("defs", []) if d["e"] and d["k"] not in ("method", "field")]
            r["n_exports"] += len(ex)
            if len(r["exports"]) < 40:
                r["exports"] += [f"{pp.basename(p)}:{x}" for x in ex[: 40 - len(r["exports"])]]
        r["parse_errors"] += 1 if f.get("parse_errors") else 0
        c = churn.get(p)
        if c:
            r["authors"].update(c["authors"])
        for o in owners_of(p):
            r["owners"][o] += 1
    # module churn in commits = distinct commits is not recoverable from per-file counts; use the max file count
    # plus the sum as "file-changes" (documented): churn_commits = sum of per-file commit counts
    for p in files:
        c = churn.get(p)
        if c:
            mods[file_mod[p]]["churn_commits"] += c["commits"]
    medges: dict[tuple, dict] = {}
    for e in edges:
        a, b = file_mod.get(e["src"]), mod_of_target(e["dst"])
        if a is None or b is None or a == b:
            continue
        r = medges.setdefault((a, b), {"weight": 0, "test_weight": 0, "type_weight": 0, "lazy_weight": 0,
                                       "samples": []})
        if files[e["src"]].get("test"):
            r["test_weight"] += 1
        elif e.get("lazy"):
            r["lazy_weight"] += 1
        else:
            r["weight"] += 1
            if e.get("type_only"):
                r["type_weight"] += 1
            elif len(r["samples"]) < 5:      # evidence = eager, non-test, value imports
                r["samples"].append(f"{e['src']}:{e['line']}")
    for (a, b), r in medges.items():
        if r["weight"] or r["lazy_weight"]:
            mods[a].setdefault("deps_out", []).append(b)
            mods[b].setdefault("deps_in", []).append(a)
    for m in mods.values():
        m["deps_out"] = sorted(set(m.get("deps_out", [])))
        m["deps_in"] = sorted(set(m.get("deps_in", [])))
        m["fan_out"], m["fan_in"] = len(m["deps_out"]), len(m["deps_in"])
        m["langs"] = dict(m["langs"].most_common())
        m["lang"] = next(iter(m["langs"]), None)
        m["top_authors"] = [a for a, _ in m.pop("authors").most_common(5)]
        m["owners"] = [o for o, _ in m["owners"].most_common(5)] or m["top_authors"][:3]
        m["owners_source"] = "CODEOWNERS" if m["owners"] and m["owners"] != m["top_authors"][:3] else "git log authors"
        m["mismatches"] = 0
    for pr in probs:
        mods[file_mod[pr["src"]]]["mismatches"] += 1
    return mods, medges
