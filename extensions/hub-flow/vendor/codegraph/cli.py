"""`p5d code`: modular multi-language code -> hypergraph, driven by 主动式缺口检测驱动引擎.

  p5d code map REPO        tree-sitter scan -> Level-1 module graph (SQLite; --neo4j GRAPH also batch-writes Neo4j)
  p5d code gaps            module detectors (default) or --level expanded (per-module shards in a process pool)
  p5d code expand MODULE   one module -> file/symbol hypergraph + expanded detectors + its tree
  p5d code update          incremental: re-parse files changed since the mapped commit (git diff + worktree)
  p5d code tree            project -> module -> file (-> symbol with --symbols), read back from the graph
"""
from __future__ import annotations

import json
import os
import sys

HELP = ("Code -> hypergraph for Python/Go/Java/JS/TS/C/C++/Rust/C# (tree-sitter): Level-1 module graph with "
        "expand-on-demand, incremental update by git diff, Neo4j batch writes, module/expanded gap detection")


def add_arguments(p) -> None:
    sub = p.add_subparsers(dest="code_cmd", required=True)

    def common(x, db=True):
        if db:
            x.add_argument("--db", help="State key in PostgreSQL (default: .p5d/code/<repo>; inferred if only one repository is mapped)")
            x.add_argument("--repo", help="Repository path, to locate the default DB")
        x.add_argument("--text", action="store_true", help="Human-readable output")

    m = sub.add_parser("map", help="Build the Level-1 module graph of a repository")
    m.add_argument("repo")
    m.add_argument("--db")
    m.add_argument("--max-modules", type=int, default=None,
                   help="Override: fixed module budget (old greedy partition) instead of build units + size split")
    m.add_argument("--module-files", type=int, default=300, help="Size split: max files per module (300)")
    m.add_argument("--module-loc", type=int, default=100_000, help="Size split: max non-blank LOC per module (100000)")
    m.add_argument("--depth", type=int, help="Fixed module depth instead of the budgeted partition")
    m.add_argument("--since", default="6 months ago", help="Churn window for git log (default: 6 months ago)")
    m.add_argument("--workers", type=int, help="Parser processes (default: CPU count)")
    m.add_argument("--neo4j", metavar="GRAPH", help="Also batch-write the graph to Neo4j under this name")
    m.add_argument("--no-symbols", action="store_true", help="With --neo4j: skip CodeSymbol nodes")
    m.add_argument("--gaps", action="store_true", help="Run the module detectors right after mapping")
    m.add_argument("--text", action="store_true")

    u = sub.add_parser("update", help="Incremental update from git diff since the last map/update")
    common(u)
    u.add_argument("--base", help="Diff from this commit instead of the stored one")
    u.add_argument("--workers", type=int)
    u.add_argument("--neo4j", metavar="GRAPH", help="Also apply the change set to this Neo4j graph")
    u.add_argument("--gaps", action="store_true", help="Re-run the module detectors after the update")

    g = sub.add_parser("gaps", help="Run the code detectors (module level, or expanded per module)")
    common(g)
    g.add_argument("--level", choices=["module", "expanded"], default="module")
    g.add_argument("--modules", help="Expanded level: comma list of modules")
    g.add_argument("--suggested", type=int, metavar="N", help="Expanded level: the top N modules of suggest_expand")
    g.add_argument("--all-modules", action="store_true", help="Expanded level: every module")
    g.add_argument("--workers", type=int, default=4, help="Expanded level: shard processes (4)")
    g.add_argument("--generic", action="store_true", help="Expanded level: also run the generic engine detectors")
    g.add_argument("--from-neo4j", metavar="GRAPH", help="Module level: read modules and edges from Neo4j")
    g.add_argument("--write-tasks", metavar="GRAPH", help="Write agenda tasks to Neo4j (:Task)-[:CONCERNS]->(:CodeModule)")
    g.add_argument("--all-tiers", action="store_true", help="Include observations and refuted findings")
    g.add_argument("--detectors", help="Module level: comma list of dependency_cycle,change_impact,"
                                       "interface_mismatch,module_outlier")

    e = sub.add_parser("expand", help="Expand one module into its file/symbol graph and run expanded detectors")
    common(e)
    e.add_argument("module")
    e.add_argument("--blame", action="store_true", help="Owners from git blame (largest 15 files)")
    e.add_argument("--generic", action="store_true", help="Also run the generic engine detectors on the module graph")
    e.add_argument("--save", help="Write the module hypergraph JSON here")
    e.add_argument("--tree", action="store_true", help="Include the module tree in the output")

    t = sub.add_parser("tree", help="Project tree project -> module -> file (-> symbol), read back from the graph")
    common(t)
    t.add_argument("--module", help="Only this module (with symbols)")
    t.add_argument("--symbols", action="store_true")
    t.add_argument("--max-children", type=int, default=40)


def _db(args) -> str:
    from .store import default_db

    if getattr(args, "db", None):
        return args.db
    if getattr(args, "repo", None):
        return default_db(args.repo)
    from .store import state_keys
    found = state_keys()
    if len(found) == 1:
        return found[0]
    raise ValueError("p5d code: give --db or --repo" + (f" (found {', '.join(found)})" if found else
                                                         " (no mapped repository; run `p5d code map REPO`)"))


def _driver():
    from hypergraph import neo4j_store as S

    return S.connect()


def _gaps_text(rep) -> str:
    L = [f"{rep['engine']} ({rep['engine_en']}) — code, level {rep['level']}: tiers {rep['counts']}"]
    for t in rep["tasks"][:60]:
        L.append(f"[{t['priority']:.2f}] {t['detector_zh']}/{t['kind']}: {t['why']}")
        L.append(f"      -> {t['title']}")
        L += [f"      ↳ {e}" for e in t["evidence"][:2]]
    if rep.get("suggest_expand"):
        L.append("suggest expand:")
        L += [f"  {s['command']}   ({s['score']}, {', '.join(s['why'])})" for s in rep["suggest_expand"][:10]]
    return "\n".join(L)


def run(args):
    from . import core as C
    from .store import Store

    cmd = args.code_cmd
    if cmd == "map":
        out = C.map_repo(args.repo, args.db, args.max_modules, args.depth, args.since, args.workers,
                           args.module_files, args.module_loc)
        if args.neo4j:
            from . import neo

            d = _driver()
            try:
                out["neo4j"] = neo.write_full(d, args.neo4j, Store(out["db"]), symbols=not args.no_symbols)
            finally:
                d.close()
        if args.gaps:
            rep = C.module_gaps(Store(out["db"]))
            out["gaps"] = {"counts": rep["counts"], "tasks": rep["tasks"], "suggest_expand": rep["suggest_expand"]}
        if args.text:
            L = [f"mapped {out['repo']} -> {out['db']}",
                 f"  {out['files']} files, {out['loc']} LOC, {out['symbols']} symbols, {out['modules']} modules, "
                 f"{out['module_edges']} module edges, {out['file_edges']} import edges",
                 f"  languages: " + ", ".join(f"{k} {v['files']}f/{v['loc']}loc" for k, v in out["by_language"].items()),
                 f"  time {out['timings']['total_s']}s (parse {out['timings']['parse_s']}s), peak RSS {out['peak_rss_mb']} MB"]
            if "neo4j" in out:
                L.append(f"  neo4j {out['neo4j']['graph']}: {out['neo4j']['nodes']} {out['neo4j']['relationships']} "
                         f"in {out['neo4j']['seconds']}s")
            if "gaps" in out:
                L.append(f"  gaps: {out['gaps']['counts']}")
            return "\n".join(L), 0
        return out, 0
    db = _db(args)
    if cmd == "update":
        out = C.update(db, args.workers, args.base)
        changed, deleted, rewired = out.pop("_changed_paths"), out.pop("_deleted_paths"), out.pop("_edge_changed_paths")
        if args.neo4j:
            from . import neo

            d = _driver()
            try:
                out["neo4j"] = neo.write_incremental(d, args.neo4j, Store(db), changed, deleted, edge_changed=rewired)
            finally:
                d.close()
        if args.gaps:
            rep = C.module_gaps(Store(db))
            out["gaps"] = {"counts": rep["counts"], "tasks": rep["tasks"], "suggest_expand": rep["suggest_expand"]}
        if args.text:
            return (f"updated {out['from'][:10] if out['from'] else '?'}..{(out['to'] or '?')[:10]}: "
                    f"{out['files_changed']} files changed, {out['reparsed']} re-parsed, {out['deleted']} deleted; "
                    f"modules changed {out['changed_modules'][:10]}; impact {out['impact']['dependents']}/"
                    f"{out['impact']['of_modules']} modules; {out['timings']['total_s']}s"), 0
        return out, 0
    if cmd == "gaps":
        if args.level == "module":
            if args.from_neo4j:
                from detect import Target
                from detect import run as detect_run

                from . import neo

                d = _driver()
                try:
                    mods, medges, problems, file_mod, ctx = neo.read_module_graph(d, args.from_neo4j)
                finally:
                    d.close()
                dir_mod = {}
                for p, m in file_mod.items():
                    dir_mod.setdefault(p.rsplit("/", 1)[0] if "/" in p else "", m)
                kinds = args.detectors.split(",") if args.detectors else None
                target = Target.from_code_modules(
                    mods=mods, medges=medges, problems=problems, file_mod=file_mod, dir_mod=dir_mod,
                    provides_count=ctx.get("provides_count"), where_else=ctx.get("where_else"),
                    context=ctx, extra={"module_kinds": kinds})
                detect_run(target)
                rep = dict(target.extra.get("module_report") or {})
                rep["graph_source"] = {"source": f"neo4j:{args.from_neo4j}", "repo": ctx.get("repo"), "head": ctx.get("head")}
            else:
                rep = C.module_gaps(Store(db), args.detectors.split(",") if args.detectors else None)
        else:
            st = Store(db)
            if args.modules:
                mods = [m.strip() for m in args.modules.split(",") if m.strip()]
            elif args.all_modules:
                mods = [k or "(root)" for k in st.modules()]
            else:
                sug = C.module_gaps(st)["suggest_expand"]
                mods = [s["module"] for s in sug[: args.suggested or 5]]
            rep = C.expanded_gaps(db, mods, args.workers, args.generic)
        if args.write_tasks:
            from . import neo

            d = _driver()
            try:
                rep["tasks_written"] = neo.write_tasks(d, args.write_tasks, rep["tasks"], rep["level"])
            finally:
                d.close()
        if not args.all_tiers:
            rep["findings"] = [f for f in rep["findings"] if f["tier"] == "agenda"]
        return (_gaps_text(rep), 0) if args.text else (rep, 0)
    if cmd == "expand":
        r = C.expand_module(db, args.module, args.blame, args.generic)
        if args.save:
            r["graph"].save(args.save)
        out = {**r["module"], "report": r["report"]}
        if r["generic"] is not None:
            out["generic"] = {"counts": r["generic"]["counts"], "by_detector": r["generic"]["by_detector"],
                              "tasks": r["generic"]["tasks"][:20]}
        if args.tree:
            out["tree"] = r["tree"]
        if args.text:
            from .expand import render_tree

            m = r["module"]
            L = [f"module {m['module']}: {m['files']} files, {m['loc']} LOC, {m['symbols']} symbols; graph {m['graph']}",
                 f"  deps out ({len(m['deps_out'])}): {', '.join(m['deps_out'][:12])}",
                 f"  deps in ({len(m['deps_in'])}): {', '.join(m['deps_in'][:12])}",
                 f"  owners ({m['owners_source']}): {', '.join(m['owners'])}"]
            if m.get("blame_owners"):
                L.append(f"  blame: {', '.join(m['blame_owners'])}")
            L.append(_gaps_text(r["report"]))
            if args.tree:
                L += render_tree(r["tree"], 30)
            return "\n".join(L), 0
        return out, 0
    if cmd == "tree":
        from . import expand as X

        st = Store(db)
        if args.module:
            r = C.expand_module(db, args.module)
            tree = r["tree"]
        else:
            tree = C.project_tree(st, symbols=args.symbols)
        if args.text:
            return "\n".join(X.render_tree(tree, args.max_children)), 0
        return tree, 0
    raise ValueError(cmd)
