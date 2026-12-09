"""Module-level detectors over the Level-1 graph, emitting the engine's Finding format.

Each detector is filed under one of the engine's five detector families (主动式缺口检测驱动引擎):
  dependency_cycle     矛盾检测 contradiction   modules that depend on each other (eager, non-test, non-type-only
                                               imports); the weakest edge is suggested as the one to break
  change_impact        思想实验 thought experiment  "what breaks if this changes": many transitive dependents x
                                               high recent churn
  interface_mismatch   矛盾检测 contradiction   an importer names something the in-repo target does not declare
  module_outlier       意外检测 surprise        a module is a robust outlier (MAD z > 3.5) on >= 2 size/coupling/churn
                                               metrics among its peers
Refutation gates (tier "refuted" / "observation" instead of "agenda"):
  * a cycle closed only by test-only edges, `import type`, TYPE_CHECKING or function-local imports is not a cycle
  * a target missing >= 10 distinct names, and more names than it declares, is most likely generated at build time
    (e.g. Kafka's org.apache.kafka.common.message.*Data) -> observation "probably generated code"
  * importers that are all test fixtures (fixtures/, testdata/) are copied sample code -> observation
  * test files importing a name defined nowhere in the repository are deliberately broken (import-error tests)
    -> observation
  * importers in a build unit that compiles against a released artifact of this project (Gradle/Maven/package.json
    pin, e.g. Kafka's streams/upgrade-system-tests-*) are checked against the wrong code -> observation
change_impact: hot modules sharing one identical transitive-dependent set are merged into one finding.
Every agenda finding names modules; their union, ranked, is the suggest-expand list (`p5d code expand MODULE`).
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import defaultdict
from statistics import median

from .modmap import name as mname

FAMILY = {"dependency_cycle": "contradiction", "interface_mismatch": "contradiction",
          "change_impact": "thought_experiment", "module_outlier": "surprise",
          "dead_private_symbol": "coverage", "file_cycle": "contradiction", "symbol_outlier": "surprise"}

DESCRIBE = [
    {"key": "code.dependency_cycle", "family": "contradiction", "level": "module",
     "finds": "module dependency cycles (Tarjan SCC on eager non-test imports); suggests the weakest edge"},
    {"key": "code.change_impact", "family": "thought_experiment", "level": "module",
     "finds": "modules whose change reaches >= 25% of modules transitively and whose churn is >= p90"},
    {"key": "code.interface_mismatch", "family": "contradiction", "level": "module",
     "finds": "imports of names the in-repo target does not declare (Python, Go, Java, JS/TS)"},
    {"key": "code.module_outlier", "family": "surprise", "level": "module",
     "finds": "robust outliers on >= 2 of loc, fan-in, fan-out, churn, exports"},
    {"key": "code.dead_private_symbol", "family": "coverage", "level": "expanded",
     "finds": "module-private top-level functions never referenced"},
    {"key": "code.file_cycle", "family": "contradiction", "level": "expanded",
     "finds": "file import cycles inside one module"},
    {"key": "code.symbol_outlier", "family": "surprise", "level": "expanded",
     "finds": "functions far longer than their module's norm (MAD z > 3.5 and >= 150 lines)"},
]


def _id(*parts) -> str:
    return hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:12]


def finding(kind, tier, summary, modules, evidence, confidence, detail, action, priority, value=None):
    return {"id": f"code-{kind}-{_id(kind, *modules, summary)}", "detector": FAMILY[kind], "kind": kind,
            "tier": tier, "summary": summary, "events": [f"code:module:{m}" for m in modules],
            "modules": list(modules), "evidence": [{"locator": e} for e in evidence], "confidence": confidence,
            "detail": detail, "task": {"action": action, "value": value or summary, "confidence": confidence,
                                       "cost": 1, "priority": priority}}


# ----------------------------------------------------------------------------------------------- cycles
def _scc(nodes, adj):
    index, low, on, stack, out, i = {}, {}, set(), [], [], [0]
    for root in nodes:
        if root in index:
            continue
        work = [(root, iter(adj.get(root, ())))]
        index[root] = low[root] = i[0]; i[0] += 1; stack.append(root); on.add(root)
        while work:
            v, it = work[-1]
            nxt = next(it, None)
            if nxt is not None:
                if nxt not in index:
                    index[nxt] = low[nxt] = i[0]; i[0] += 1; stack.append(nxt); on.add(nxt)
                    work.append((nxt, iter(adj.get(nxt, ()))))
                elif nxt in on:
                    low[v] = min(low[v], index[nxt])
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop(); on.discard(w); comp.append(w)
                    if w == v:
                        break
                out.append(comp)
    return out


def cycles(mods, medges) -> list[dict]:
    def eager(v):
        return v["weight"] - v.get("type_weight", 0)

    adj = defaultdict(set)
    for (a, b), v in medges.items():
        if eager(v) > 0:
            adj[a].add(b)
    out = []
    comps = [c for c in _scc(sorted(mods), adj) if len(c) > 1]
    # refuted: cycles that only exist when lazy / type-only / test edges are counted
    adj_all = defaultdict(set)
    for (a, b), v in medges.items():
        if v["weight"] or v.get("lazy_weight") or v.get("test_weight"):
            adj_all[a].add(b)
    eager_members = {m for c in comps for m in c}
    for c in comps:
        cs = set(c)
        inner = sorted(((a, b, medges[(a, b)]) for a in c for b in adj[a] if b in cs), key=lambda x: eager(x[2]))
        a, b, w = inner[0]
        size = len(c)
        pr = 0.9 if size <= 3 else 0.7 if size <= 10 else 0.6
        members = sorted(c)
        out.append(finding(
            "dependency_cycle", "agenda",
            f"dependency cycle among {size} modules: " + " -> ".join(mname(m) for m in members[:6]) + (" ..." if size > 6 else ""),
            members[:30], w["samples"][:3] + [s for _, _, x in inner[-1:] for s in x["samples"][:1]],
            0.9, {"size": size, "members": members, "edges": len(inner),
                  "weakest_edge": {"from": a, "to": b, "imports": eager(w), "samples": w["samples"]}},
            f"break the cycle: remove the {eager(w)} import(s) from {mname(a)} to {mname(b)} (weakest edge)", pr))
    for comp in [c for c in _scc(sorted(mods), adj_all) if len(c) > 1]:
        rest = [m for m in comp if m not in eager_members]
        if len(rest) >= 2:
            out.append(finding("dependency_cycle", "refuted",
                               f"cycle among {len(comp)} modules only via test/lazy/type-only imports",
                               sorted(rest)[:30], [], 0.3, {"members": sorted(comp)},
                               "none: lazy, type-only and test imports do not form a load-time cycle", 0.1))
    return out


# ----------------------------------------------------------------------------------------------- impact
def transitive_dependents(medges) -> dict[str, set]:
    rev = defaultdict(set)
    for (a, b), v in medges.items():
        if v["weight"] or v.get("lazy_weight"):
            rev[b].add(a)
    memo = {}
    for m in list(rev):
        seen, stack = set(), [m]
        while stack:
            for x in rev[stack.pop()]:
                if x not in seen and x != m:
                    seen.add(x)
                    stack.append(x)
        memo[m] = seen
    return memo


def _pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return 0
    k = (len(xs) - 1) * q
    lo = math.floor(k)
    return xs[lo] + (xs[min(lo + 1, len(xs) - 1)] - xs[lo]) * (k - lo)


def change_impact(mods, medges, frac=0.25, q=0.9) -> list[dict]:
    deps = transitive_dependents(medges)
    churns = [m["churn_commits"] for m in mods.values() if m["churn_commits"] > 0]
    p90 = _pct(churns, q)
    n = len(mods)
    out = []
    hits = [k for k, m in mods.items() if len(deps.get(k, set())) >= frac * n and m["churn_commits"] >= p90 > 0]
    groups = defaultdict(list)
    for k in hits:
        # compare dependents outside the hot set: members of one cycle depend on each other, which would make
        # otherwise identical sets differ by exactly those members
        groups[frozenset(deps.get(k, set()) - set(hits))].append(k)
    for _key, ks in groups.items():
        if len(ks) < 2:
            continue
        dset = set().union(*(deps.get(k, set()) for k in ks))
        # several hot modules with one and the same dependent set (usually members of one big cycle): one finding
        ks.sort(key=lambda k: -mods[k]["churn_commits"])
        churn = sum(mods[k]["churn_commits"] for k in ks)
        out.append(finding(
            "change_impact", "agenda",
            f"{len(ks)} hot modules ({', '.join(mname(k) for k in ks[:4])}{', ...' if len(ks) > 4 else ''}) changed in "
            f"{churn} file-commits recently and share one transitive-dependent set ({len(dset)}/{n} modules)",
            ks[:20], [f"module {mname(k)}: fan_in={mods[k]['fan_in']} churn={mods[k]['churn_commits']}" for k in ks[:5]],
            0.8, {"dependents": len(dset), "modules": n, "merged_modules": ks, "churn_commits": churn, "p90_churn": p90},
            f"guard the shared surface of {mname(ks[0])} and {len(ks) - 1} more: contract tests at the boundary to the "
            f"{len(dset)} dependents", round(0.5 + 0.5 * len(dset) / max(n, 1), 2)))
    merged = {k for ks in groups.values() if len(ks) >= 2 for k in ks}
    for k, m in mods.items():
        d = deps.get(k, set())
        if k in merged:
            continue
        if len(d) >= frac * n and m["churn_commits"] >= p90 > 0:
            out.append(finding(
                "change_impact", "agenda",
                f"{mname(k)} changed in {m['churn_commits']} file-commits recently and {len(d)}/{n} modules depend "
                f"on it transitively", [k], [f"module {mname(k)}: fan_in={m['fan_in']} churn={m['churn_commits']}"],
                0.8, {"dependents": len(d), "modules": n, "churn_commits": m["churn_commits"], "p90_churn": p90,
                      "direct_dependents": m["deps_in"][:20], "owners": m.get("owners")},
                f"guard {mname(k)}: add contract tests / review owners {', '.join(m.get('owners') or [])[:80]}",
                round(0.5 + 0.5 * len(d) / max(n, 1), 2)))
    return out


# ----------------------------------------------------------------------------------------------- interface
def interface_mismatch(mods, problems, file_mod, dir_mod, provides_count=None, where_else=None, context=None) -> list[dict]:
    context = context or {}
    pinned = context.get("pinned_units") or {}
    test_srcs = set(context.get("test_importers") or ())
    defined_any = set(context.get("defined_anywhere") or ())

    def pinned_unit(src):
        return next((u for u in pinned if src.startswith(u + "/")), None)

    by_target = defaultdict(set)
    for p in problems:
        by_target[p["target"]].add(p["name"])
    groups = defaultdict(list)
    for p in problems:
        groups[(file_mod.get(p["src"]), p["target"])].append(p)
    # the same missing names imported by several modules are one problem (e.g. copies of a test harness)
    merged = defaultdict(list)
    for (sm, tgt), ps in groups.items():
        merged[(tgt, tuple(sorted({p["name"] for p in ps})))].append((sm, ps))
    out = []
    for (tgt, names), parts in sorted(merged.items()):
        names = list(names)
        srcs = sorted({sm for sm, _ in parts if sm is not None})
        ps = [p for _, x in parts for p in x]
        tm = dir_mod.get(tgt[4:]) if tgt.startswith("dir:") else file_mod.get(tgt)
        missing_total = len(by_target[tgt])
        declared = (provides_count or {}).get(tgt, 0)
        generated = missing_total >= 10 and missing_total > declared
        fixture = all(FIXTURE.search(p["src"]) for p in ps)
        # test code importing a name that is defined nowhere in the repository: a deliberately broken import
        # (import-error tests), not drift
        intentional = bool(test_srcs) and all(p["src"] in test_srcs for p in ps) and not (set(names) & defined_any)
        units = {pinned_unit(p["src"]) for p in ps}
        pinned_rel = None not in units and bool(units)
        hints = {n: where_else[n] for n in names if where_else and n in where_else}
        tier = "observation" if generated or fixture or intentional or pinned_rel else "agenda"
        who = mname(srcs[0]) if len(srcs) == 1 else f"{len(srcs)} modules ({mname(srcs[0])}, ...)"
        summary = (f"{who} import{'s' if len(srcs) == 1 else ''} {', '.join(names[:5])}{' ...' if len(names) > 5 else ''}"
                   f" from {tgt.removeprefix('dir:')}, which does not declare {'it' if len(names) == 1 else 'them'}")
        moved = "".join(f" ({n} is declared in {hints[n][0]})" for n in list(hints)[:1])
        out.append(finding(
            "interface_mismatch", tier, summary + (" (target looks generated at build time)" if generated else "")
            + (" (importer is a test fixture)" if fixture else "")
            + (" (test imports a name defined nowhere in the repo: deliberately broken fixture)" if intentional and not fixture else "")
            + (" (importer compiles against a released artifact, not this source)" if pinned_rel else ""),
            (srcs[:20] + [tm]) if tm is not None else srcs[:20], [f"{p['src']}:{p['line']}" for p in ps[:5]],
            0.5 if generated else 0.8,
            {"language": ps[0]["lang"], "target": tgt, "names": names, "imports": len(ps), "importer_modules": srcs,
             "target_missing_total": missing_total, "target_declares": declared, "probably_generated": generated,
             "fixture": fixture, "intentional_test_fixture": intentional,
             "pinned_release": {u: pinned[u][:2] for u in sorted(units)} if pinned_rel else None,
             "declared_elsewhere": hints},
            "check the build-time generator output" if generated else f"fix the import in {ps[0]['src']}:{ps[0]['line']}{moved}",
            0.4 if generated else 0.85))
    return out


# ----------------------------------------------------------------------------------------------- outliers
FIXTURE = re.compile(r"(^|/)(fixtures?|testdata|__fixtures__|test-fixtures)/")
METRICS = ("loc", "fan_in", "fan_out", "churn_commits", "n_exports")


def robust_z(values: dict[str, float]) -> dict[str, float]:
    xs = list(values.values())
    if len(xs) < 8:
        return {k: 0.0 for k in values}
    med = median(xs)
    mad = median(abs(x - med) for x in xs)
    if mad == 0:
        mad = (sum(abs(x - med) for x in xs) / len(xs)) * 1.2533 or 1.0
        return {k: (v - med) / mad for k, v in values.items()}
    return {k: 0.6745 * (v - med) / mad for k, v in values.items()}


def outliers(mods, z_cut=3.5) -> list[dict]:
    """Peers are the modules with production code; test-only modules have no exports or non-test edges by
    construction and would collapse the spread."""
    peers = {k: v for k, v in mods.items() if v["files"] > v["test_files"]}
    zs = {m: robust_z({k: math.log1p(v.get(m, 0)) for k, v in peers.items()}) for m in METRICS}
    out = []
    for k, v in peers.items():
        hot = {m: round(zs[m][k], 1) for m in METRICS if zs[m][k] > z_cut}
        if len(hot) >= 2:
            out.append(finding(
                "module_outlier", "agenda",
                f"{mname(k)} is an outlier on {', '.join(hot)} ({', '.join(f'{m}={v.get(m)}' for m in hot)})", [k],
                [f"module {mname(k)}"], 0.6, {"z": hot, "values": {m: v.get(m) for m in METRICS}},
                f"review whether {mname(k)} should be split or its coupling reduced", round(0.4 + 0.05 * len(hot), 2)))
        elif len(hot) == 1:
            out.append(finding("module_outlier", "observation", f"{mname(k)} is an outlier on {next(iter(hot))}", [k],
                               [f"module {mname(k)}"], 0.4, {"z": hot}, "none", 0.1))
    return out


# ----------------------------------------------------------------------------------------------- run
def run_module(mods, medges, problems, file_mod, dir_mod, provides_count=None, where_else=None, detectors=None,
               context=None) -> dict:
    import time

    t0 = time.time()
    fs, errors, by = [], [], {}
    plan = {"dependency_cycle": lambda: cycles(mods, medges),
            "change_impact": lambda: change_impact(mods, medges),
            "interface_mismatch": lambda: interface_mismatch(mods, problems, file_mod, dir_mod, provides_count, where_else,
                                                             context),
            "module_outlier": lambda: outliers(mods)}
    for k, fn in plan.items():
        if detectors and k not in detectors:
            continue
        t = time.time()
        try:
            r = fn()
        except Exception as e:  # noqa: BLE001
            errors.append({"detector": k, "error": repr(e)})
            r = []
        fs += r
        by[k] = {"agenda": sum(f["tier"] == "agenda" for f in r), "observation": sum(f["tier"] == "observation" for f in r),
                 "refuted": sum(f["tier"] == "refuted" for f in r), "ms": round((time.time() - t) * 1000)}
    return report(fs, by, errors, "module", time.time() - t0)


def suggest_expand(findings, mods=None, limit=20) -> list[dict]:
    score = defaultdict(float)
    why = defaultdict(list)
    for f in findings:
        if f["tier"] != "agenda":
            continue
        for m in f.get("modules", []):
            score[m] += f["task"]["priority"]
            if len(why[m]) < 3:
                why[m].append(f["kind"])
    ranked = sorted(score, key=lambda m: -score[m])[:limit]
    return [{"module": mname(m), "score": round(score[m], 2), "why": why[m], "command": f"p5d code expand {mname(m)!r}"}
            for m in ranked]


def report(findings, by, errors, level, seconds) -> dict:
    from hypergraph.engine import NAME_EN, NAME_ZH, tasks_from

    counts = {t: sum(f["tier"] == t for f in findings) for t in ("agenda", "observation", "refuted")}
    findings.sort(key=lambda f: ({"agenda": 0, "observation": 1, "refuted": 2}[f["tier"]], -f["task"]["priority"]))
    return {"engine": NAME_ZH, "engine_en": NAME_EN, "level": level, "counts": counts, "by_detector": by,
            "errors": errors, "seconds": round(seconds, 2), "tasks": tasks_from(findings), "findings": findings,
            "suggest_expand": suggest_expand(findings)}
