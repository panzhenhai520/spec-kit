"""map (full build) and update (incremental by git diff)."""
from __future__ import annotations

import os
import posixpath as pp
import json
import re
import resource
import time
from collections import defaultdict
from multiprocessing import get_context

from . import git as G
from . import langs as L
from . import modmap as M
from .resolve import Index, resolve_all
from .scan import scan_file
from .store import Store, default_db

EXCLUDE = {".git", "node_modules", "vendor", "third_party", "third-party", "_vendor", "dist", "build", "out",
           "__pycache__", "testdata", ".venv", "venv", "site-packages", "bower_components"}


def peak_rss_mb() -> float:
    """Peak RSS of this (coordinating) process in MB; parser workers are reported by worker_peak_rss_mb()."""
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def worker_peak_rss_mb() -> float:
    """Largest peak RSS of any finished child process (a parser worker or git), in MB."""
    return round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024, 1)


# Applied to every listed path, including git-tracked ones: vendored third-party code. Build-output names
# (build/dist/out) are only pruned while walking a non-git tree (list_paths): in a git repo such directories are
# gitignored when they hold output, and tracked ones are real sources (e.g. VS Code's build/ scripts, 369 files).
THIRD_PARTY = {".git", "node_modules", "vendor", "third_party", "third-party", "_vendor", "__pycache__", ".venv", "venv",
               "site-packages", "bower_components"}


def source_paths(all_paths) -> list[str]:
    out = []
    for p in all_paths:
        lang = L.language_of(p)
        if not lang or p.endswith((".min.js",)):
            continue
        parts = p.split("/")[:-1]
        if THIRD_PARTY.intersection(parts) or (lang == "go" and "testdata" in parts):   # the go tool ignores testdata
            continue
        out.append(p)
    return sorted(out)


def list_paths(repo: str) -> list[str]:
    if G.is_repo(repo):   # --cached also lists files deleted in the worktree but not yet staged
        return [p for p in G.ls_files(repo) if os.path.lexists(os.path.join(repo, p))]
    out = []
    for d, dirs, files in os.walk(repo):
        dirs[:] = [x for x in dirs if x not in EXCLUDE]
        rel = os.path.relpath(d, repo)
        out += [f if rel == "." else f"{rel}/{f}".replace(os.sep, "/") for f in files]
    return out


def scan_many(repo: str, paths: list[str], workers: int) -> dict[str, dict]:
    if workers <= 1 or len(paths) < 64:
        return {p: scan_file((repo, p)) for p in paths}
    with get_context("fork").Pool(workers) as pool:
        return {f["path"]: f for f in pool.imap_unordered(scan_file, [(repo, p) for p in paths], chunksize=16)}


def _graph(repo, facts, all_paths, partition, churn, timings):
    t = time.time()
    idx = Index(repo, facts, set(all_paths))
    edges, probs = resolve_all(idx)
    timings["resolve_s"] = round(time.time() - t, 2)
    t = time.time()
    ld = M.logical_dirs(list(facts))
    mods_set = set(partition)
    file_mod = {p: M.module_of(ld[p], mods_set) for p in facts}
    owners = G.CodeOwners(repo, set(all_paths)) if G.is_repo(repo) else None
    mods, medges = M.build_modules(facts, edges, probs, file_mod, churn,
                                   (owners.owners if owners and owners.rules else (lambda p: [])))
    timings["modules_s"] = round(time.time() - t, 2)
    return edges, probs, file_mod, mods, medges, ld, (owners.source if owners else None)


def _brace_body(txt: str, start: int) -> str:
    depth, i = 0, txt.find("{", start)
    if i < 0:
        return ""
    for j in range(i, len(txt)):
        depth += {"{": 1, "}": -1}.get(txt[j], 0)
        if depth == 0:
            return txt[i:j + 1]
    return txt[i:]


def pinned_release_units(repo: str, all_paths, facts: dict) -> dict[str, list[str]]:
    """Build units that compile against a *released* artifact of this same project instead of its in-repo source
    (compatibility / upgrade test harnesses). Their imports are checked against the wrong code, so a mismatch there
    is true but not actionable. Gradle `project(':x') { ... libs.alias ... }` with the alias mapped to
    group:artifact:version, and Maven <dependency> with the project's groupId and a literal version.
    Returns unit dir -> evidence."""
    paths = set(all_paths)
    read = lambda q: open(os.path.join(repo, q), encoding="utf-8", errors="replace").read()  # noqa: E731
    own_groups = set()
    pk = defaultdict(int)
    for f in facts.values():
        if f.get("lang") in ("java", "scala") and f.get("package"):
            pk[".".join(f["package"].split(".")[:3])] += 1
    if pk:
        own_groups.add(max(pk, key=pk.get))
    out: dict[str, list[str]] = {}
    gradle = [q for q in paths if q.endswith((".gradle", ".gradle.kts"))]
    alias = {}
    for q in gradle:
        try:
            txt = read(q)
        except OSError:
            continue
        for m in re.finditer(r"^\s*group\s*=\s*['\"]([\w.]+)['\"]", txt, re.M):
            own_groups.add(m.group(1))
        for m in re.finditer(r"^\s*(\w+)\s*:\s*\"([\w.-]+):([\w.-]+):([^\"]+)\"", txt, re.M):
            alias[m.group(1)] = (m.group(2), m.group(3), m.group(4))
    for q in gradle:
        try:
            txt = read(q)
        except OSError:
            continue
        for m in re.finditer(r"project\(\s*['\"]:([\w.:-]+)['\"]\s*\)\s*\{", txt):
            body = _brace_body(txt, m.end() - 1)
            unit = m.group(1).replace(":", "/")
            for a in re.findall(r"libs\.(\w+)", body):
                g = alias.get(a)
                if g and g[0] in own_groups:
                    out.setdefault(unit, []).append(f"{q}: libs.{a} = {':'.join(g)}")
            for g, art, v in re.findall(r"['\"]([\w.-]+):([\w.-]+):([\w.$-]+)['\"]", body):
                if g in own_groups:
                    out.setdefault(unit, []).append(f"{q}: {g}:{art}:{v}")
    poms = [q for q in paths if pp.basename(q) == "pom.xml"]
    for q in sorted(poms, key=len)[:1]:
        try:
            m = re.search(r"<groupId>([\w.-]+)</groupId>", read(q))
            if m:
                own_groups.add(m.group(1))
        except OSError:
            pass
    for q in poms:
        try:
            txt = read(q)
        except OSError:
            continue
        for dep in re.findall(r"<dependency>(.*?)</dependency>", txt, re.S):
            g = re.search(r"<groupId>([\w.-]+)</groupId>", dep)
            v = re.search(r"<version>([^<]+)</version>", dep)
            if g and v and g.group(1) in own_groups and "${" not in v.group(1):
                out.setdefault(pp.dirname(q), []).append(f"{q}: {g.group(1)} {v.group(1)}")
    # npm/pnpm is not covered: a workspace member named like a public package (VS Code's extensions/gulp vs the
    # gulp dependency) cannot be told apart from a pin of an own release without resolving versions
    out.pop("", None)                          # never demote the whole repository root
    return out


def mismatch_context(idx_facts: dict, probs: list[dict], pinned: dict | None = None) -> dict:
    """For the detectors: how many names each mismatch target declares, where else a missing name is declared,
    which missing names are declared anywhere at all (tests included), which importers are test files, and
    which build units compile against a released artifact of this project."""
    names = {p["name"] for p in probs}
    where = defaultdict(list)
    anywhere = set()
    for path, f in idx_facts.items():
        for d in f.get("defs", []):
            if d["n"] in names:
                anywhere.add(d["n"])
        if f.get("test"):
            continue
        for d in f.get("defs", []):
            if d["n"] in names and d["e"] and d["k"] not in ("method", "field") and len(where[d["n"]]) < 3:
                where[d["n"]].append(path)
    count = {}
    by_dir = defaultdict(list)
    for path in idx_facts:
        by_dir[pp.dirname(path)].append(path)
    for p in probs:
        t = p["target"]
        if t not in count:
            files = by_dir.get(t[4:], []) if t.startswith("dir:") else [t]
            count[t] = len({n for x in files for n in idx_facts.get(x, {}).get("provides", [])})
    return {"provides_count": count, "where_else": dict(where), "defined_anywhere": sorted(anywhere),
            "test_importers": sorted({p["src"] for p in probs if idx_facts.get(p["src"], {}).get("test")}),
            "pinned_units": pinned or {}}


def _gradle_includes(repo: str, all_paths) -> list[str]:
    out = []
    for sp in all_paths:
        if pp.basename(sp) not in ("settings.gradle", "settings.gradle.kts"):
            continue
        try:
            txt = open(os.path.join(repo, sp), encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        base = pp.dirname(sp)
        for stmt in re.findall(r"^\s*include\s*\(?([^\n]+)", txt, re.M):
            for name in re.findall(r"['\"]:?([\w.:-]+)['\"]", stmt):
                out.append(pp.join(base, name.replace(":", "/")).strip("/"))
    return out


def map_repo(repo: str, db: str | None = None, max_modules: int | None = None, depth: int | None = None,
             since: str = "6 months ago", workers: int | None = None, max_module_files: int = M.MAX_MODULE_FILES,
             max_module_loc: int = M.MAX_MODULE_LOC) -> dict:
    repo = os.path.abspath(repo)
    db = db or default_db(repo)
    workers = workers or max(1, (os.cpu_count() or 2))
    T0 = time.time()
    timings = {}
    t = time.time()
    all_paths = list_paths(repo)
    paths = source_paths(all_paths)
    timings["list_s"] = round(time.time() - t, 2)
    t = time.time()
    facts = scan_many(repo, paths, workers)
    timings["parse_s"] = round(time.time() - t, 2)
    t = time.time()
    churn = G.churn(repo, since) if G.is_repo(repo) else {}
    timings["churn_s"] = round(time.time() - t, 2)
    t = time.time()
    ld = M.logical_dirs(list(facts))
    units = {}
    if max_modules is None and depth is None:
        # default: real build/package units, split by size so no module exceeds the file/LOC budget
        units = M.build_units(all_paths, ld, _gradle_includes(repo, all_paths))
        partition = M.partition_units(ld, {p: f.get("loc", 0) for p, f in facts.items()}, units,
                                      max_module_files, max_module_loc)
        mode = {"mode": "units", "max_module_files": max_module_files, "max_module_loc": max_module_loc,
                "units": len(units)}
    else:
        # override: fixed module budget (test code counts 1/5, so production code gets the finer modules) or depth
        partition = M.partition(ld, {p: max(1, f.get("loc", 0) // (5 if f.get("test") else 1)) for p, f in facts.items()},
                                max_modules or 300, depth)
        mode = {"mode": "depth" if depth is not None else "max_modules", "max_modules": max_modules, "depth": depth}
    timings["modules_partition_s"] = round(time.time() - t, 2)
    edges, probs, file_mod, mods, medges, _, own_src = _graph(repo, facts, all_paths, partition, churn, timings)
    t = time.time()
    st = Store(db, fresh=True)
    st.save_files(facts, file_mod)
    st.save_graph(edges, probs, mods, medges, churn, partition)
    st.set_meta(mismatch_context=mismatch_context(facts, probs, pinned_release_units(repo, all_paths, facts)))
    st.set_meta(partition_mode=mode)
    st.set_meta(repo=repo, head=G.head(repo) if G.is_repo(repo) else None, since=since, max_modules=max_modules,
                depth=depth, mapped_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), codeowners=own_src)
    st.commit()
    timings["store_s"] = round(time.time() - t, 2)
    timings["total_s"] = round(time.time() - T0, 2)
    return {"db": db, "repo": repo, **summary(facts, mods, medges, edges, probs), "partition": mode, "timings": timings,
            "peak_rss_mb": peak_rss_mb(), "largest_child_rss_mb": worker_peak_rss_mb(), "workers": workers, "db_mb": st.size_mb()}


def summary(facts, mods, medges, edges, probs) -> dict:
    langs = defaultdict(lambda: [0, 0])
    for f in facts.values():
        langs[f["lang"]][0] += 1
        langs[f["lang"]][1] += f.get("loc", 0)
    return {"files": len(facts), "loc": sum(f.get("loc", 0) for f in facts.values()),
            "by_language": {k: {"files": v[0], "loc": v[1]} for k, v in sorted(langs.items(), key=lambda x: -x[1][1])},
            "symbols": sum(len(f.get("defs", [])) for f in facts.values()),
            "parse_errors": sum(1 for f in facts.values() if f.get("parse_errors")),
            "generated_files": sum(1 for f in facts.values() if f.get("generated")),
            "skipped_large": sum(1 for f in facts.values() if f.get("skipped")),
            "modules": len(mods), "module_edges": sum(1 for v in medges.values() if v["weight"] or v.get("lazy_weight")),
            "file_edges": len(edges), "interface_mismatch_candidates": len(probs),
            "largest_modules": [{"module": M.name(k), "files": m["files"], "loc": m["loc"]}
                                for k, m in sorted(mods.items(), key=lambda kv: -kv[1]["files"])[:3]],
            "largest_module_loc": max((m["loc"] for m in mods.values()), default=0)}


def dependents(medges, start: set[str]) -> set[str]:
    rev = defaultdict(set)
    for (a, b), v in medges.items():
        if v["weight"] or v.get("lazy_weight"):
            rev[b].add(a)
    seen, stack = set(start), list(start)
    while stack:
        for x in rev[stack.pop()]:
            if x not in seen:
                seen.add(x)
                stack.append(x)
    return seen - start


def update(db: str, workers: int | None = None, base: str | None = None) -> dict:
    """Re-parse only files changed since the mapped commit (git diff + worktree), re-resolve, rebuild the module
    layer on the stored partition, and report what changed plus the change-impact set."""
    T0 = time.time()
    st = Store(db)
    meta = st.meta()
    repo = meta["repo"]
    workers = workers or max(1, (os.cpu_count() or 2))
    timings = {}
    t = time.time()
    old_files = st.file_index()
    base = base or meta.get("head")
    all_paths = list_paths(repo)
    now = set(source_paths(all_paths))
    diff = G.changed(repo, base) if base else {}
    touched = {p for p in diff if p in now or p in old_files}
    added_or_mod = sorted(p for p in touched if p in now)
    deleted = sorted(p for p in touched if p not in now and p in old_files)
    # files present now but never mapped (e.g. a language newly enabled) are scanned too
    added_or_mod = sorted(set(added_or_mod) | (now - set(old_files)))
    timings["diff_s"] = round(time.time() - t, 2)
    t = time.time()
    facts = st.load_facts()
    timings["load_s"] = round(time.time() - t, 2)
    t = time.time()
    new = scan_many(repo, added_or_mod, workers)
    changed_content = [p for p in added_or_mod if p not in old_files or old_files[p][0] != new[p].get("sha")]
    for p in deleted:
        facts.pop(p, None)
    facts.update(new)
    timings["parse_s"] = round(time.time() - t, 2)
    t = time.time()
    churn = st.churn()
    head = G.head(repo)
    if base and head and base != head:
        for p, c in G.churn_range(repo, f"{base}..{head}").items():
            r = churn.setdefault(p, {"commits": 0, "authors": c["authors"].__class__()})
            r["commits"] += c["commits"]
            r["authors"].update(c["authors"])
    timings["churn_s"] = round(time.time() - t, 2)
    old_mods, old_medges = st.modules(), st.medges()
    partition = st.partition()
    old_edge_keys = st.edge_keys()
    edges, probs, file_mod, mods, medges, _, _ = _graph(repo, facts, all_paths, partition, churn, timings)
    t = time.time()
    # unchanged files whose imports now resolve differently (a target was added/removed/renamed, a tsconfig or
    # package manifest changed, ...): their outgoing edges must be rewritten too, not just the re-parsed files'
    new_edge_keys: dict[str, set] = {}
    for e in edges:
        new_edge_keys.setdefault(e["src"], set()).add((e["dst"], e["line"]))
    content = set(changed_content)
    edge_changed = sorted(p for p in set(old_edge_keys) | set(new_edge_keys)
                          if p in file_mod and p not in content and old_edge_keys.get(p, set()) != new_edge_keys.get(p, set()))
    st.save_files({p: facts[p] for p in added_or_mod}, file_mod, replace_all=False, delete=deleted)
    st.save_graph(edges, probs, mods, medges, churn)
    st.set_meta(mismatch_context=mismatch_context(facts, probs, pinned_release_units(repo, all_paths, facts)))
    st.set_meta(head=head, updated_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    st.commit()
    timings["store_s"] = round(time.time() - t, 2)
    changed_mods = sorted({file_mod[p] for p in changed_content} | {old_files[p][1] for p in deleted if old_files[p][1] is not None})
    module_diff = sorted(k for k in set(mods) | set(old_mods)
                         if _strip(mods.get(k)) != _strip(old_mods.get(k)))
    edge_diff = sorted(f"{a} -> {b}" for a, b in set(medges) | set(old_medges)
                       if (medges.get((a, b)) or {}).get("weight") != (old_medges.get((a, b)) or {}).get("weight"))
    impact = dependents(medges, set(changed_mods))
    timings["total_s"] = round(time.time() - T0, 2)
    return {"db": db, "repo": repo, "from": base, "to": head, "files_changed": len(touched),
            "reparsed": len(added_or_mod), "content_changed": len(changed_content), "deleted": len(deleted),
            "changed_modules": changed_mods, "modules_with_new_metrics": module_diff, "module_edges_changed": edge_diff,
            "impact": {"dependents": len(impact), "of_modules": len(mods), "sample": sorted(impact)[:20]},
            **summary(facts, mods, medges, edges, probs), "timings": timings, "peak_rss_mb": peak_rss_mb(),
            "largest_child_rss_mb": worker_peak_rss_mb(),
            "edges_changed_in_unchanged_files": len(edge_changed),
            "_changed_paths": changed_content, "_deleted_paths": deleted, "_edge_changed_paths": edge_changed}


def _strip(m):
    if m is None:
        return None
    return {k: v for k, v in m.items() if k not in ("top_authors", "owners", "owners_source")}


def module_gaps(st: Store, detectors=None) -> dict:
    from detect import Target
    from detect import run as detect_run

    meta = st.meta()
    target = Target.from_code_modules(st, extra={"module_kinds": detectors})
    detect_run(target)
    rep = dict(target.extra.get("module_report") or {})
    if not rep:
        from .detect import report
        rep = report([], {}, [], "module", 0)
    rep["graph_source"] = {"source": f"postgresql:{st.key}", "repo": meta.get("repo"), "head": meta.get("head")}
    return rep


# ----------------------------------------------------------------------------------------------- expand
def resolve_module(st: Store, name: str) -> str:
    mods = st.modules()
    key = "" if name in ("(root)", "", ".") else name.strip("/")
    if key in mods:
        return key
    hits = [k for k in mods if k.endswith("/" + key) or k.startswith(key + "/")]
    if len(hits) == 1:
        return hits[0]
    raise LookupError(f"no module {name!r}" + (f"; did you mean: {', '.join(sorted(hits)[:8])}" if hits else ""))


def _module_ctx(st: Store):
    file_mod = {p: m for p, (_, m) in st.file_index().items()}
    dir_mod = {}
    for p, m in file_mod.items():
        dir_mod.setdefault(pp.dirname(p), m)
    return file_mod, dir_mod


def expand_module(db: str, module: str, blame: bool = False, generic: bool = False, ctx=None) -> dict:
    from . import expand as X

    t0 = time.time()
    st = Store(db)
    meta = st.meta()
    repo = meta["repo"]
    key = resolve_module(st, module)
    file_mod, dir_mod = ctx or _module_ctx(st)
    files = st.files_of(key)
    facts = st.facts_of(files)
    edges = [e for e in st.edges_from(files)]
    g, aux = X.build_graph(repo, key, facts, edges, file_mod, dir_mod)
    t_graph = time.time() - t0
    import_names = st.imported_names()
    t = time.time()
    fs = []
    by = {}
    for k, fn in (("dead_private_symbol", lambda: X.dead_private(repo, key, facts, import_names, G.is_repo(repo))),
                  ("file_cycle", lambda: X.file_cycles(key, facts, edges)),
                  ("symbol_outlier", lambda: X.symbol_outliers(key, facts))):
        t1 = time.time()
        r = fn()
        fs += r
        by[k] = {"agenda": sum(f["tier"] == "agenda" for f in r), "observation": sum(f["tier"] == "observation" for f in r),
                 "refuted": 0, "ms": round((time.time() - t1) * 1000)}
    generic_rep = None
    if generic:
        from hypergraph.engine import run as engine_run

        generic_rep = engine_run(g, source={"source": f"codegraph:{key}"})
        by["engine_generic"] = generic_rep["counts"]
    tree = X.tree_from_graph(g)
    m = st.modules()[key]
    info = {"module": M.name(key), "files": len(files), "loc": m["loc"], "symbols": sum(len(f["defs"]) for f in facts.values()),
            "graph": g.stats(), "deps_out": m["deps_out"], "deps_in": m["deps_in"], "exports": m["exports"][:20],
            "owners": m["owners"], "owners_source": m["owners_source"], "churn_commits": m["churn_commits"],
            "seconds": {"graph": round(t_graph, 2), "detect": round(time.time() - t, 2), "total": round(time.time() - t0, 2)}}
    if blame:
        info["blame_owners"] = X.blame_owners(repo, sorted(files, key=lambda p: -facts[p].get("loc", 0)))
    from .detect import report
    rep = report(fs, by, [], "expanded", time.time() - t)
    return {"module": info, "report": rep, "tree": tree, "graph": g, "generic": generic_rep}


def _expand_worker(args):
    db, key, generic = args
    try:
        r = expand_module(db, key if key else "(root)", generic=generic)
        return {"module": key, "findings": r["report"]["findings"], "by": r["report"]["by_detector"],
                "seconds": r["module"]["seconds"]["total"], "symbols": r["module"]["symbols"],
                "graph": r["module"]["graph"]}
    except Exception as e:  # noqa: BLE001
        return {"module": key, "error": repr(e), "findings": [], "by": {}, "seconds": 0}


def expanded_gaps(db: str, modules: list[str], workers: int = 4, generic: bool = False) -> dict:
    """Per-module shards of the expanded detectors, in a process pool."""
    from concurrent.futures import ProcessPoolExecutor

    from .detect import report

    t0 = time.time()
    st = Store(db)
    keys = [resolve_module(st, m) for m in modules]
    jobs = [(db, k, generic) for k in keys]
    if workers <= 1 or len(jobs) == 1:
        res = [_expand_worker(j) for j in jobs]
    else:
        with ProcessPoolExecutor(max_workers=workers, mp_context=get_context("fork")) as ex:
            res = list(ex.map(_expand_worker, jobs))
    fs = [f for r in res for f in r["findings"]]
    by = defaultdict(lambda: {"agenda": 0, "observation": 0, "refuted": 0, "ms": 0})
    for r in res:
        for k, v in r["by"].items():
            if isinstance(v, dict) and "ms" in v:
                for kk in ("agenda", "observation", "refuted", "ms"):
                    by[k][kk] += v[kk]
    rep = report(fs, dict(by), [{"module": r["module"], "error": r["error"]} for r in res if r.get("error")],
                 "expanded", time.time() - t0)
    rep["shards"] = [{"module": M.name(r["module"]), "seconds": r["seconds"], "findings": len(r["findings"]),
                      "symbols": r.get("symbols"), "graph": r.get("graph")} for r in res]
    rep["workers"] = workers
    return rep


def project_graph(st: Store, symbols: bool = False):
    """The whole project as a hypergraph of contains events (project -> module -> file [-> symbol])."""
    from hypergraph.graph import Hypergraph
    from hypergraph.schema import Entity, Event, Prov

    meta = st.meta()
    repo = meta["repo"]
    g = Hypergraph()
    pid = f"code:project:{os.path.basename(repo.rstrip('/'))}"
    g.add_entity(Entity(id=pid, type="code_project", name=pid, prov=[Prov(repo, quote=pid, adapter="codegraph")]))
    for k in st.modules():
        mid = f"code:module:{k}"
        g.add_entity(Entity(id=mid, type="code_module", name=mid, prov=[Prov(k or ".", quote=M.name(k), adapter="codegraph")]))
        g.add_event(Event(id=f"contains:{mid}", type="contains", roles={"parent": [pid], "child": [mid]},
                          prov=[Prov(k or ".", quote="module", adapter="codegraph")]))
    facts = st.load_facts() if symbols else None
    for p, (_, m) in st.file_index().items():
        fid = f"code:file:{p}"
        g.add_entity(Entity(id=fid, type="code_file", name=fid, prov=[Prov(p, line=1, adapter="codegraph")]))
        g.add_event(Event(id=f"contains:{fid}", type="contains", roles={"parent": [f"code:module:{m}"], "child": [fid]},
                          prov=[Prov(p, line=1, adapter="codegraph")]))
        if symbols:
            for d in facts[p].get("defs", []):
                sid = f"code:symbol:{p}::{d['n']}@{d['l']}"
                g.add_entity(Entity(id=sid, type="code_symbol", name=sid, prov=[Prov(p, line=d["l"], symbol=d["n"])]))
                g.add_event(Event(id=f"contains:{sid}", type="contains", roles={"parent": [fid], "child": [sid]},
                                  prov=[Prov(p, line=d["l"], symbol=d["n"])]))
    return g


def project_tree(st: Store, symbols: bool = False) -> dict:
    from .expand import tree_from_graph

    return tree_from_graph(project_graph(st, symbols))
