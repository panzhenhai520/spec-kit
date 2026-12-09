"""Neo4j persistence for the code graph: batched UNWIND writes (full and incremental) and module-graph reads.

Labels (all carry `graph`): CodeProject, CodeModule, CodeFile, CodeSymbol, Task
Relations: (:CodeProject)-[:CONTAINS]->(:CodeModule)-[:CONTAINS]->(:CodeFile)-[:CONTAINS]->(:CodeSymbol)
           (:CodeModule)-[:DEPENDS_ON {weight, test_weight, lazy_weight, type_weight}]->(:CodeModule)
           (:CodeFile)-[:IMPORTS {line}]->(:CodeFile)   (:CodeFile)-[:IMPORTS_PACKAGE {line}]->(:CodeModule)
           (:Task)-[:CONCERNS]->(:CodeModule)
"""
from __future__ import annotations

import json
import time
from collections import defaultdict

BATCH = 2000
INDEXES = [
    "CREATE INDEX code_project IF NOT EXISTS FOR (n:CodeProject) ON (n.graph)",
    "CREATE INDEX code_module IF NOT EXISTS FOR (n:CodeModule) ON (n.graph, n.key)",
    "CREATE INDEX code_file IF NOT EXISTS FOR (n:CodeFile) ON (n.graph, n.path)",
    "CREATE INDEX code_symbol IF NOT EXISTS FOR (n:CodeSymbol) ON (n.graph, n.sid)",
    "CREATE INDEX code_symbol_file IF NOT EXISTS FOR (n:CodeSymbol) ON (n.graph, n.file)",
    "CREATE INDEX code_task IF NOT EXISTS FOR (n:Task) ON (n.graph, n.id)",
]


def _run_batched(session, q, rows, **kw) -> int:
    n = 0
    for i in range(0, len(rows), BATCH):
        session.run(q, rows=rows[i:i + BATCH], **kw).consume()
        n += 1
    return n


def _delete_all(session, graph):
    for label in ("CodeSymbol", "CodeFile", "CodeModule", "CodeProject"):
        while True:
            c = session.run(f"MATCH (n:{label} {{graph:$g}}) WITH n LIMIT 20000 DETACH DELETE n RETURN count(*) AS c",
                            g=graph).single()["c"]
            if not c:
                break
    session.run("MATCH (t:Task {graph:$g}) WHERE t.engine_level IS NOT NULL DETACH DELETE t", g=graph).consume()


def _module_rows(st, mods, problems_by_mod):
    return [{"key": k, "name": k or "(root)", "loc": m["loc"], "files": m["files"], "fan_in": m["fan_in"],
             "fan_out": m["fan_out"], "churn": m["churn_commits"], "owners": m.get("owners") or [],
             "lang": m.get("lang"), "data": json.dumps(m), "problems": json.dumps(problems_by_mod.get(k, []))}
            for k, m in mods.items()]


def _file_rows(facts_iter):
    files, syms = [], []
    for p, f, mod in facts_iter:
        files.append({"path": p, "lang": f["lang"], "loc": f.get("loc", 0), "test": bool(f.get("test")), "module": mod,
                      "sha": f.get("sha")})
        for d in f.get("defs", []):
            syms.append({"sid": f"{p}::{d['n']}@{d['l']}", "name": d["n"], "kind": d["k"], "exported": d["e"],
                         "line": d["l"], "end": d.get("end", d["l"]), "file": p})
    return files, syms


Q_FILES = ("UNWIND $rows AS r MATCH (m:CodeModule {graph:$g, key:r.module}) "
           "CREATE (f:CodeFile {graph:$g, path:r.path, lang:r.lang, loc:r.loc, test:r.test, module:r.module, sha:r.sha}) "
           "CREATE (m)-[:CONTAINS]->(f)")
Q_SYMS = ("UNWIND $rows AS r MATCH (f:CodeFile {graph:$g, path:r.file}) "
          "CREATE (s:CodeSymbol {graph:$g, sid:r.sid, name:r.name, kind:r.kind, exported:r.exported, line:r.line, "
          "end:r.end, file:r.file}) CREATE (f)-[:CONTAINS]->(s)")
Q_IMP = ("UNWIND $rows AS r MATCH (a:CodeFile {graph:$g, path:r.src}) MATCH (b:CodeFile {graph:$g, path:r.dst}) "
         "CREATE (a)-[:IMPORTS {line:r.line}]->(b)")
Q_IMPP = ("UNWIND $rows AS r MATCH (a:CodeFile {graph:$g, path:r.src}) MATCH (b:CodeModule {graph:$g, key:r.mod}) "
          "CREATE (a)-[:IMPORTS_PACKAGE {line:r.line}]->(b)")
Q_MODS = ("UNWIND $rows AS r MERGE (m:CodeModule {graph:$g, key:r.key}) SET m.name=r.name, m.loc=r.loc, "
          "m.files=r.files, m.fan_in=r.fan_in, m.fan_out=r.fan_out, m.churn=r.churn, m.owners=r.owners, m.lang=r.lang, "
          "m.data=r.data, m.problems=r.problems "
          "WITH m MATCH (p:CodeProject {graph:$g}) MERGE (p)-[:CONTAINS]->(m)")
Q_DEPS = ("UNWIND $rows AS r MATCH (a:CodeModule {graph:$g, key:r.a}) MATCH (b:CodeModule {graph:$g, key:r.b}) "
          "CREATE (a)-[:DEPENDS_ON {weight:r.weight, test_weight:r.test_weight, lazy_weight:r.lazy_weight, "
          "type_weight:r.type_weight}]->(b)")


def _import_rows(edges, file_mod, dir_mod, only_src=None, only_dst=None):
    imp, impp, seen = [], [], set()
    for e in edges:
        k = (e["src"], e["dst"], e["line"])   # one relationship per (source file, target, line), in both write paths
        if k in seen:
            continue
        seen.add(k)
        if only_src is not None and e["src"] not in only_src and (only_dst is None or e["dst"] not in only_dst):
            continue
        if e["dst"].startswith("dir:"):
            m = dir_mod.get(e["dst"][4:])
            if m is not None and (only_src is None or e["src"] in only_src):
                impp.append({"src": e["src"], "mod": m, "line": e["line"]})
        elif e["dst"] in file_mod:
            imp.append({"src": e["src"], "dst": e["dst"], "line": e["line"]})
    return imp, impp


def _dep_rows(medges):
    return [{"a": a, "b": b, "weight": v["weight"], "test_weight": v["test_weight"], "lazy_weight": v.get("lazy_weight", 0),
             "type_weight": v.get("type_weight", 0)} for (a, b), v in medges.items()]


def _problems_by_mod(problems, file_mod):
    out = defaultdict(list)
    for p in problems:
        out[file_mod.get(p["src"])].append(p)
    return out


def write_full(driver, graph: str, st, symbols: bool = True) -> dict:
    t0 = time.time()
    meta = st.meta()
    mods, medges, problems, edges = st.modules(), st.medges(), st.problems(), st.edges()
    fidx = st.file_index()
    file_mod = {p: m for p, (_, m) in fidx.items()}
    dir_mod = {}
    for p, m in file_mod.items():
        dir_mod.setdefault(p.rsplit("/", 1)[0] if "/" in p else "", m)
    batches = 0
    with driver.session() as s:
        for q in INDEXES:
            s.run(q).consume()
        _delete_all(s, graph)
        s.run("CREATE (p:CodeProject {graph:$g, repo:$repo, head:$head, ctx:$ctx})", g=graph, repo=meta["repo"],
              head=meta.get("head"), ctx=json.dumps(meta.get("mismatch_context") or {})).consume()
        batches += _run_batched(s, Q_MODS, _module_rows(st, mods, _problems_by_mod(problems, file_mod)), g=graph)
        rows = [(p, f, file_mod[p]) for p, f in st.load_facts().items()]
        files, syms = _file_rows(rows)
        del rows
        batches += _run_batched(s, Q_FILES, files, g=graph)
        if symbols:
            batches += _run_batched(s, Q_SYMS, syms, g=graph)
        imp, impp = _import_rows(edges, file_mod, dir_mod)
        batches += _run_batched(s, Q_IMP, imp, g=graph)
        batches += _run_batched(s, Q_IMPP, impp, g=graph)
        batches += _run_batched(s, Q_DEPS, _dep_rows(medges), g=graph)
    return {"graph": graph, "mode": "full", "batches": batches, "seconds": round(time.time() - t0, 2),
            **counts(driver, graph)}


def write_incremental(driver, graph: str, st, changed: list[str], deleted: list[str], symbols: bool = True,
                      edge_changed: list[str] | None = None) -> dict:
    """Rewrite only the changed/deleted files (+ their symbols and imports), the outgoing imports of unchanged files
    whose resolution changed (``edge_changed``), all module properties, and DEPENDS_ON."""
    t0 = time.time()
    meta = st.meta()
    mods, medges, problems = st.modules(), st.medges(), st.problems()
    fidx = st.file_index()
    file_mod = {p: m for p, (_, m) in fidx.items()}
    dir_mod = {}
    for p, m in file_mod.items():
        dir_mod.setdefault(p.rsplit("/", 1)[0] if "/" in p else "", m)
    touched = set(changed) | set(deleted)
    batches = 0
    with driver.session() as s:
        if s.run("MATCH (p:CodeProject {graph:$g}) RETURN count(p) AS c", g=graph).single()["c"] == 0:
            raise LookupError(f"no code graph {graph!r} in Neo4j: run `p5d code map --neo4j {graph}` first")
        s.run("MATCH (p:CodeProject {graph:$g}) SET p.head=$head, p.ctx=$ctx", g=graph, head=meta.get("head"),
              ctx=json.dumps(meta.get("mismatch_context") or {})).consume()
        rows = [{"path": p} for p in touched]
        batches += _run_batched(s, "UNWIND $rows AS r MATCH (f:CodeFile {graph:$g, path:r.path}) "
                                   "OPTIONAL MATCH (f)-[:CONTAINS]->(x:CodeSymbol) DETACH DELETE x, f", rows, g=graph)
        batches += _run_batched(s, Q_MODS, _module_rows(st, mods, _problems_by_mod(problems, file_mod)), g=graph)
        s.run("MATCH (m:CodeModule {graph:$g}) WHERE NOT m.key IN $keys DETACH DELETE m", g=graph, keys=list(mods)).consume()
        facts = st.facts_of([p for p in changed if p in file_mod])
        files, syms = _file_rows([(p, f, file_mod[p]) for p, f in facts.items()])
        batches += _run_batched(s, Q_FILES, files, g=graph)
        if symbols:
            batches += _run_batched(s, Q_SYMS, syms, g=graph)
        ch = set(facts)
        ec = sorted(set(edge_changed or ()) - ch - set(deleted))
        rows = [{"path": p} for p in ec]
        batches += _run_batched(s, "UNWIND $rows AS r MATCH (f:CodeFile {graph:$g, path:r.path})-[x:IMPORTS|IMPORTS_PACKAGE]->() "
                                   "DELETE x", rows, g=graph)
        seen, edges = set(), []
        for e in st.edges_from(sorted(ch)) + st.edges_to(sorted(ch)) + st.edges_from(ec):   # dedup: overlaps
            k = (e["src"], e["dst"], e["line"])
            if k not in seen:
                seen.add(k)
                edges.append(e)
        imp, impp = _import_rows(edges, file_mod, dir_mod, only_src=ch | set(ec), only_dst=ch)
        batches += _run_batched(s, Q_IMP, imp, g=graph)
        batches += _run_batched(s, Q_IMPP, impp, g=graph)
        s.run("MATCH (:CodeModule {graph:$g})-[r:DEPENDS_ON]->() DELETE r", g=graph).consume()
        batches += _run_batched(s, Q_DEPS, _dep_rows(medges), g=graph)
    return {"graph": graph, "mode": "incremental", "files_rewritten": len(files), "files_deleted": len(deleted),
            "edge_rewired_files": len(ec),
            "batches": batches, "seconds": round(time.time() - t0, 2), **counts(driver, graph)}


def counts(driver, graph: str) -> dict:
    with driver.session() as s:
        nodes = {r["l"]: r["c"] for r in s.run(
            "MATCH (n) WHERE n.graph=$g AND (n:CodeProject OR n:CodeModule OR n:CodeFile OR n:CodeSymbol) "
            "RETURN labels(n)[0] AS l, count(*) AS c", g=graph)}
        rels = {r["t"]: r["c"] for r in s.run(
            "MATCH (n)-[r]->() WHERE n.graph=$g AND (n:CodeProject OR n:CodeModule OR n:CodeFile) "
            "RETURN type(r) AS t, count(*) AS c", g=graph)}
    return {"nodes": nodes, "relationships": rels}


def read_module_graph(driver, graph: str):
    """-> (mods, medges, problems, file_mod, ctx) from Neo4j, for `p5d code gaps --from-neo4j`."""
    with driver.session() as s:
        p = s.run("MATCH (p:CodeProject {graph:$g}) RETURN p.ctx AS ctx, p.repo AS repo, p.head AS head", g=graph).single()
        if p is None:
            raise LookupError(f"no code graph {graph!r} in Neo4j")
        mods, problems = {}, []
        for r in s.run("MATCH (m:CodeModule {graph:$g}) RETURN m.key AS k, m.data AS d, m.problems AS pr", g=graph):
            mods[r["k"]] = json.loads(r["d"])
            problems += json.loads(r["pr"] or "[]")
        medges = {}
        for r in s.run("MATCH (a:CodeModule {graph:$g})-[e:DEPENDS_ON]->(b:CodeModule) "
                       "RETURN a.key AS a, b.key AS b, e.weight AS w, e.test_weight AS tw, e.lazy_weight AS lw, "
                       "e.type_weight AS yw", g=graph):
            medges[(r["a"], r["b"])] = {"weight": r["w"], "test_weight": r["tw"], "lazy_weight": r["lw"],
                                        "type_weight": r["yw"], "samples": []}
        file_mod = {r["p"]: r["m"] for r in s.run("MATCH (f:CodeFile {graph:$g}) RETURN f.path AS p, f.module AS m",
                                                  g=graph)}
    return mods, medges, problems, file_mod, {**json.loads(p["ctx"] or "{}"), "repo": p["repo"], "head": p["head"]}


def write_tasks(driver, graph: str, tasks: list[dict], level: str) -> int:
    rows = [{"id": t["id"], "title": t["title"], "detector": t["detector"], "kind": t["kind"], "priority": t["priority"],
             "why": t["why"], "modules": [e.removeprefix("code:module:") for e in t["events"]]} for t in tasks]
    with driver.session() as s:
        _run_batched(s, "UNWIND $rows AS r MERGE (t:Task {graph:$g, id:r.id}) SET t.title=r.title, t.detector=r.detector, "
                        "t.kind=r.kind, t.priority=r.priority, t.why=r.why, t.engine=$engine, t.engine_level=$level "
                        "WITH t, r UNWIND r.modules AS k MATCH (m:CodeModule {graph:$g, key:k}) MERGE (t)-[:CONCERNS]->(m)",
                     rows, g=graph, engine="Proactive Gap Detection Engine", level=level)
    return len(rows)
