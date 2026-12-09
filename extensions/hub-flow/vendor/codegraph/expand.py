"""Expand-on-demand: one module -> a file/symbol hypergraph, the project tree, and expanded-level detectors.

Graph ids (the tree project -> module -> file -> symbol is read back from `contains` events, so it is 1:1 with
the graph by construction; tests assert it):
  code:project:<repo>   code:module:<key>   code:file:<path>   code:symbol:<path>::<name>@<line>
Events: contains (parent, child) | references (from symbol, to symbol, in-module by name) |
        imports (file -> in-module file, or -> other module entity)
"""
from __future__ import annotations

import os
import posixpath as pp
import re
import subprocess
import time
from collections import Counter, defaultdict
from statistics import median

from hypergraph.graph import Hypergraph
from hypergraph.schema import Entity, Event, Prov

from . import langs as L
from .detect import FAMILY, _scc, finding, report, robust_z  # noqa: F401
from .modmap import name as mname

ID_TYPES = ("identifier", "field_identifier", "type_identifier", "property_identifier", "constant",
            "shorthand_property_identifier", "package_identifier")


def _ids_query(gram: str):
    import tree_sitter as ts
    import tree_sitter_language_pack as tslp

    lang = tslp.get_language(gram)
    pats = []
    for t in ID_TYPES:
        try:
            ts.Query(lang, f"({t}) @i")
            pats.append(f"({t}) @i")
        except Exception:  # noqa: BLE001
            pass
    return ts.Query(lang, "\n".join(pats))


_IDQ: dict = {}


def identifiers(root: str, path: str, lang: str) -> list[tuple[str, int]]:
    import tree_sitter as ts

    gram = L.grammar_of(lang, path)
    q = _IDQ.get(gram) or _IDQ.setdefault(gram, _ids_query(gram))
    data = open(os.path.join(root, path), "rb").read()
    tree = L.parser(gram).parse(data)
    return [(n.text.decode("utf-8", "replace"), n.start_point[0] + 1)
            for n in ts.QueryCursor(q).captures(tree.root_node).get("i", [])]


def sym_id(path, d):
    return f"code:symbol:{path}::{d['n']}@{d['l']}"


def build_graph(repo: str, module: str, facts: dict[str, dict], edges: list[dict], file_mod: dict[str, str],
                dir_mod: dict[str, str], with_refs: bool = True) -> tuple[Hypergraph, dict]:
    g = Hypergraph()
    proj = os.path.basename(repo.rstrip("/"))
    pid, mid = f"code:project:{proj}", f"code:module:{module}"
    g.add_entity(Entity(id=pid, type="code_project", name=pid, prov=[Prov(repo, quote=proj, adapter="codegraph")]))
    g.add_entity(Entity(id=mid, type="code_module", name=mid, attrs={"key": module},
                        prov=[Prov(module or ".", quote=mname(module), adapter="codegraph")]))
    g.add_event(Event(id=f"contains:{mid}", type="contains", roles={"parent": [pid], "child": [mid]},
                      prov=[Prov(module or ".", quote="module", adapter="codegraph")]))
    by_name = defaultdict(list)
    for path, f in sorted(facts.items()):
        fid = f"code:file:{path}"
        g.add_entity(Entity(id=fid, type="code_file", name=fid, attrs={"lang": f["lang"], "loc": f.get("loc", 0),
                                                                        "test": bool(f.get("test"))},
                            prov=[Prov(path, line=1, adapter="codegraph")]))
        g.add_event(Event(id=f"contains:{fid}", type="contains", roles={"parent": [mid], "child": [fid]},
                          prov=[Prov(path, line=1, adapter="codegraph")]))
        for d in f.get("defs", []):
            sid = sym_id(path, d)
            g.add_entity(Entity(id=sid, type="code_symbol", name=sid,
                                attrs={"name": d["n"], "kind": d["k"], "exported": d["e"], "line": d["l"],
                                       "end": d.get("end", d["l"]), "lines": d.get("end", d["l"]) - d["l"] + 1},
                                prov=[Prov(path, line=d["l"], line_end=d.get("end"), symbol=d["n"], adapter="codegraph")]))
            g.add_event(Event(id=f"contains:{sid}", type="contains", roles={"parent": [fid], "child": [sid]},
                              prov=[Prov(path, line=d["l"], symbol=d["n"], adapter="codegraph")]))
            by_name[d["n"]].append((path, d))
    for e in edges:
        if e["src"] not in facts:
            continue
        tgt_mod = dir_mod.get(e["dst"][4:]) if e["dst"].startswith("dir:") else file_mod.get(e["dst"])
        if e["dst"] in facts:
            to = f"code:file:{e['dst']}"
        elif tgt_mod is not None and tgt_mod != module:
            to = f"code:module:{tgt_mod}"
            if to not in g.entities:
                g.add_entity(Entity(id=to, type="code_module_ref", name=to, attrs={"key": tgt_mod},
                                    prov=[Prov(tgt_mod or ".", quote=mname(tgt_mod), adapter="codegraph")]))
        else:
            continue
        g.add_event(Event(id=f"imports:{e['src']}:{e['line']}:{e['dst']}", type="imports",
                          roles={"from": [f"code:file:{e['src']}"], "to": [to]},
                          attrs={**({"names": e["names"][:20]} if e["names"] else {}), "lazy": e.get("lazy", False), "type_only": e["type_only"]},
                          prov=[Prov(e["src"], line=e["line"] or 1, adapter="codegraph")]))
    refcount = Counter()
    if with_refs:
        for path, f in facts.items():
            if f.get("skipped") or f.get("error"):
                continue
            fdefs = [d for d in f.get("defs", []) if d["k"] in ("function", "method")]
            try:
                ids = identifiers(repo, path, f["lang"])
            except OSError:
                continue
            last = max([ln for _, ln in ids] + [d.get("end", d["l"]) for d in fdefs] + [1])
            enc_at = [None] * (last + 2)          # innermost enclosing function per line: outer spans first
            for d in sorted(fdefs, key=lambda d: (d["l"], -d.get("end", d["l"]))):
                for ln in range(d["l"], d.get("end", d["l"]) + 1):
                    enc_at[ln] = d
            seen = set()
            for nm, line in ids:
                refcount[nm] += 1
                if nm not in by_name:
                    continue
                enc = enc_at[line]
                if enc is None or (enc["n"] == nm and enc["l"] == line):
                    continue
                for tp, td in by_name[nm][:3]:
                    key = (path, enc["n"], enc["l"], tp, td["n"], td["l"])
                    if key in seen or (tp == path and td is enc):
                        continue
                    seen.add(key)
                    g.add_event(Event(id=f"references:{sym_id(path, enc)}->{sym_id(tp, td)}", type="references",
                                      roles={"from": [sym_id(path, enc)], "to": [sym_id(tp, td)]},
                                      prov=[Prov(path, line=line, symbol=enc["n"], adapter="codegraph")]))
    return g, {"refcount": refcount}


def tree_from_graph(g: Hypergraph) -> dict:
    kids = defaultdict(list)
    has_parent = set()
    for ev in g.events.values():
        if ev.type == "contains":
            for p in ev.role("parent"):
                for c in ev.role("child"):
                    kids[p].append(c)
                    has_parent.add(c)
    roots = [e for e in g.entities if e.startswith("code:project:") and e not in has_parent]

    def walk(n):
        return {c: walk(c) for c in sorted(kids.get(n, []))}

    return {r: walk(r) for r in roots}


def tree_from_facts(repo: str, module_files: dict[str, dict[str, dict]]) -> dict:
    proj = f"code:project:{os.path.basename(repo.rstrip('/'))}"
    return {proj: {f"code:module:{m}": {f"code:file:{p}": {sym_id(p, d): {} for d in sorted(f.get("defs", []), key=lambda d: sym_id(p, d))}
                                        for p, f in sorted(files.items())}
                   for m, files in sorted(module_files.items())}}


def render_tree(t: dict, max_children: int = 50, depth: int = 0, out=None) -> list[str]:
    out = [] if out is None else out
    for k, v in t.items():
        label = k.split(":", 2)[-1] if not k.startswith("code:symbol:") else k.split("::", 1)[-1]
        out.append("  " * depth + label)
        items = list(v.items())
        render_tree(dict(items[:max_children]), max_children, depth + 1, out)
        if len(items) > max_children:
            out.append("  " * (depth + 1) + f"... {len(items) - max_children} more")
    return out


# ----------------------------------------------------------------------------------------------- detectors
SKIP_NAMES = re.compile(r"^(main|init|setup|teardown|test\w*|Test\w*|Benchmark\w*|Example\w*|Fuzz\w*|__\w+__)$")


def _git_grep_users(repo: str, name: str, exclude: str) -> int:
    r = subprocess.run(["git", "-C", repo, "grep", "-l", "-w", "-F", name, "--", ".", f":(exclude){exclude}"],
                       capture_output=True, text=True)
    return len([x for x in r.stdout.splitlines() if x])


def dead_private(repo, module, facts, import_names: set, is_git: bool) -> list[dict]:
    """Module-private top-level functions never named anywhere else: token count over the module's files
    (identifiers and strings, e.g. getattr / reflection), then `git grep -w` over the rest of the repo."""
    out = []
    texts = {}
    tokens = Counter()
    for p2 in facts:
        try:
            texts[p2] = open(os.path.join(repo, p2), encoding="utf-8", errors="replace").read()
        except OSError:
            texts[p2] = ""
        tokens.update(TOKEN.findall(texts[p2]))
    for path, f in facts.items():
        if f.get("test") or f.get("generated") or f["lang"] in ("java", "csharp", "scala") or path.endswith((".d.ts", "__init__.py")):
            continue
        lines = None
        for d in f.get("defs", []):
            if d["k"] != "function" or d["e"] or SKIP_NAMES.match(d["n"]) or d["n"] in import_names:
                continue
            if tokens[d["n"]] > 1:
                continue
            lines = lines or texts[path].splitlines()
            before = lines[d["l"] - 2] if 2 <= d["l"] <= len(lines) + 1 else ""
            if before.lstrip().startswith(("@", "//export", "//go:linkname", "#[")):   # decorators / cgo / attrs
                continue
            if is_git and _git_grep_users(repo, d["n"], path) > 0:     # refute: named anywhere else in the repo
                continue
            out.append(finding("dead_private_symbol", "agenda",
                               f"{d['n']} in {path} is private and never referenced", [module],
                               [f"{path}:{d['l']}"], 0.75,
                               {"symbol": d["n"], "file": path, "line": d["l"], "lines": d.get("end", d["l"]) - d["l"] + 1,
                                "checked": "module tokens + git grep -w over the repo"},
                               f"delete or use {d['n']} ({path}:{d['l']})", 0.5))
    return out


TOKEN = re.compile(r"[A-Za-z_$][\w$]*")


def file_cycles(module, facts, edges) -> list[dict]:
    adj = defaultdict(set)
    w = Counter()
    for e in edges:
        if e["src"] in facts and e["dst"] in facts and not e.get("lazy") and not e["type_only"] \
                and not facts[e["src"]].get("test"):
            adj[e["src"]].add(e["dst"])
            w[(e["src"], e["dst"])] += 1
    out = []
    for c in _scc(sorted(facts), adj):
        if len(c) < 2:
            continue
        cs = set(c)
        inner = sorted(((a, b) for a in c for b in adj[a] if b in cs), key=lambda x: w[x])
        a, b = inner[0]
        out.append(finding("file_cycle", "agenda", f"import cycle among {len(c)} files in {mname(module)}: "
                           + " -> ".join(sorted(c)[:4]) + (" ..." if len(c) > 4 else ""), [module],
                           sorted(c)[:5], 0.8, {"files": sorted(c), "weakest_edge": [a, b]},
                           f"break the cycle at {a} -> {b}", 0.6))
    return out


def symbol_outliers(module, facts, z_cut=3.5, min_lines=150) -> list[dict]:
    sizes = {}
    for path, f in facts.items():
        if f.get("test") or f.get("generated"):      # generated lexers/parsers are long by construction
            continue
        for d in f.get("defs", []):
            if d["k"] in ("function", "method"):
                sizes[(path, d["n"], d["l"])] = d.get("end", d["l"]) - d["l"] + 1
    if len(sizes) < 8:
        return []
    zs = robust_z({k: float(v) for k, v in sizes.items()})
    out = []
    for (path, n, line), v in sizes.items():
        if zs[(path, n, line)] > z_cut and v >= min_lines:
            out.append(finding("symbol_outlier", "agenda" if v >= 300 else "observation",
                               f"{n} ({path}:{line}) is {v} lines; the module median is {median(sizes.values()):.0f}",
                               [module], [f"{path}:{line}"], 0.6, {"lines": v, "z": round(zs[(path, n, line)], 1)},
                               f"consider splitting {n}", 0.35))
    return out


def blame_owners(repo, files: list[str], cap: int = 15) -> list[str]:
    from .git import blame_owners as bo

    c = Counter()
    for p in files[:cap]:
        c.update(bo(repo, p))
    return [f"{a} ({n} lines)" for a, n in c.most_common(5)]
